"""Roles on Brain pages: seeding from structured signals, and the one decision route.

A role says how an organization relates to the tenant (``self``, ``competitor``,
``customer`` ...). Two rules govern every write here:

* **Structured signals seed, text never does.** A role is seeded only from a record the
  tenant keeps as data: the organization's own name (the ``self`` page), the tenant's
  competitor records, or a role an operator names on the command line. Nothing here reads
  a page body to guess a relationship. Every other organization stays ``unknown`` and
  waits for a person.
* **The backfill only adds.** It never changes a role that is accepted, and never a role a
  person decided. It adds a seed to a page with no role, or turns a proposed ``unknown`` into
  a seed. When a signal goes away the role stays, and the plan reports it.
* **A person decides.** :func:`set_page_role` is the decision route: an organization
  administrator makes one role current on a page. It ends the roles that were current
  (``valid_to``), drops any proposed entry, and records who decided in ``source_ref``.
  The existing page-edit path (``brain_review``) carries a title and a body, not a role,
  so a role change has this route and no other.

Only an accepted, current role is knowledge (:func:`brain_ontology.accepted_roles`).
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone
from typing import Any, Iterable

from django.apps import apps
from django.db import transaction
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias

from . import brain_reads, brain_review
from .brain_ontology import (
    ROLE_STATUS_ACCEPTED,
    ROLE_STATUS_PROPOSED,
    ROLE_VOCABULARY,
    TENANT_TERM_MAX,
    accepted_roles,
    clean_term,
    is_valid_role,
)
from .models import BrainPage
from .services import (
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _validate_context,
)

#: Page types that describe an organization or a person. A role applies to these only.
ROLE_PAGE_TYPES: frozenset[str] = frozenset({"company", "account", "person"})
#: Only organizations are seeded from structured signals; a person page has no structured
#: role signal today and stays ``unknown`` until a person decides.
ORGANIZATION_PAGE_TYPES: frozenset[str] = frozenset({"company", "account"})

SIGNAL_SELF = "signal:organization"
SIGNAL_COMPETITOR_RECORD = "signal:competitor"
SIGNAL_OPERATOR = "operator:backfill_brain_roles"
SIGNAL_RECORD_PREFIX = "signal:"
HUMAN_PREFIX = "member:"


def _norm(text: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").casefold())


@dataclass(frozen=True)
class RoleSeed:
    role: str
    source_ref: str


@dataclass
class BackfillPlan:
    """What the backfill would write, per page, and why."""

    organization_id: str
    changes: list[dict[str, Any]] = field(default_factory=list)
    unchanged: int = 0
    protected: int = 0
    kept: int = 0
    skipped: int = 0
    signal_gone: list[str] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        found: dict[str, int] = {}
        for change in self.changes:
            key = change["role"]
            found[key] = found.get(key, 0) + 1
        return found


def competitor_records(organization: Any) -> list[tuple[set[str], str]]:
    """The tenant's own competitor records as ``(names, source_ref)``.

    The record is ``content.Competitor`` (name, slug, aliases), the data the sequence and
    battle-card features already use. It is read through the app registry, so this module
    holds no import of that app, and a stack without it yields no signal.
    """

    try:
        model = apps.get_model("content", "Competitor")
    except LookupError:
        return []
    records: list[tuple[set[str], str]] = []
    rows = model.objects.filter(organization=organization, is_active=True)
    for row in rows:
        names = {_norm(row.name), _norm(row.slug)}
        names.update(_norm(alias) for alias in (row.aliases or []) if isinstance(alias, str))
        names.discard("")
        if names:
            records.append((names, f"{SIGNAL_COMPETITOR_RECORD}:{row.pk}"))
    return records


def _page_names(page: BrainPage) -> set[str]:
    names = {_norm(page.title), _norm(page.slug)}
    aliases = (page.facets or {}).get("aliases") if isinstance(page.facets, dict) else None
    if isinstance(aliases, list):
        names.update(_norm(alias) for alias in aliases if isinstance(alias, str))
    names.discard("")
    return names


def seed_for_page(
    page: BrainPage,
    *,
    organization: Any,
    competitors: Iterable[tuple[set[str], str]],
    operator_competitor_slugs: frozenset[str] = frozenset(),
) -> RoleSeed | None:
    """The role a structured signal gives this page, or ``None`` (then it is ``unknown``)."""

    if page.page_type not in ORGANIZATION_PAGE_TYPES:
        return None
    names = _page_names(page)
    own = {_norm(getattr(organization, "name", "")), _norm(getattr(organization, "slug", ""))}
    own.discard("")
    if names & own:
        return RoleSeed("self", f"{SIGNAL_SELF}:{organization.pk}")
    for record_names, source_ref in competitors:
        if names & record_names:
            return RoleSeed("competitor", source_ref)
    if page.slug in operator_competitor_slugs:
        return RoleSeed("competitor", SIGNAL_OPERATOR)
    return None


def _entry(role: str, status: str, source_ref: str, now: str) -> dict[str, Any]:
    return {
        "role": role,
        "valid_from": now if status == ROLE_STATUS_ACCEPTED else None,
        "valid_to": None,
        "source_ref": source_ref,
        "status": status,
    }


def _decided_by_person(page: BrainPage) -> bool:
    """A person decided a role on this page, now or earlier. The backfill leaves it alone."""

    return any(
        isinstance(entry, dict)
        and entry.get("status") == ROLE_STATUS_ACCEPTED
        and str(entry.get("source_ref") or "").startswith(HUMAN_PREFIX)
        for entry in (page.roles or [])
    )


def _signal_gone(page: BrainPage, seed: RoleSeed | None) -> bool:
    """A record gave this page its current role, and the record no longer gives it."""

    for entry in page.roles or []:
        if (
            isinstance(entry, dict)
            and str(entry.get("source_ref") or "").startswith(SIGNAL_RECORD_PREFIX)
            and accepted_roles([entry])
            and (seed is None or seed.role != entry.get("role"))
        ):
            return True
    return False


def _roles_with_seed(existing: Iterable[Any] | None, target: dict[str, Any]) -> list[dict[str, Any]]:
    """The page's roles after the backfill adds ``target``.

    Every entry that was ever a role (accepted, or ended) stays in the list as history.
    Only a proposed placeholder is replaced, because it recorded no decision.
    """

    kept = [
        dict(entry)
        for entry in (existing or [])
        if isinstance(entry, dict) and entry.get("status") != ROLE_STATUS_PROPOSED
    ]
    kept.append(target)
    return kept


def plan_backfill(
    organization: Any,
    *,
    operator_competitor_slugs: Iterable[str] = (),
    now: datetime | None = None,
) -> BackfillPlan:
    """Read every role-bearing page and say what the backfill would write. Writes nothing.

    The backfill only adds or proposes. A page that already holds a current accepted role
    is kept as it is, whoever or whatever accepted it. A page a person ever decided is
    kept as it is. A page with no role gets the seed a structured signal gives it, or a
    proposed ``unknown``. A page whose signal has gone is reported in ``signal_gone`` and
    keeps its role. A second run, with or without the same flags, therefore writes nothing.
    """

    moment = (now or timezone.now()).astimezone(dt_timezone.utc).isoformat()
    competitors = competitor_records(organization)
    operator = frozenset(str(slug).strip() for slug in operator_competitor_slugs if str(slug).strip())
    plan = BackfillPlan(organization_id=str(organization.pk))
    pages = BrainPage.all_objects.filter(organization=organization).order_by("slug")
    for page in pages:
        if page.page_type not in ROLE_PAGE_TYPES:
            plan.skipped += 1
            continue
        seed = seed_for_page(
            page, organization=organization, competitors=competitors, operator_competitor_slugs=operator
        )
        if _decided_by_person(page):
            plan.protected += 1
            continue
        if accepted_roles(page.roles):
            plan.kept += 1
            if _signal_gone(page, seed):
                plan.signal_gone.append(page.slug)
            continue
        if seed is None:
            if page.roles:
                # A proposal or an ended role is already on record; nothing new to say.
                plan.unchanged += 1
                continue
            target = _entry("unknown", ROLE_STATUS_PROPOSED, "", moment)
        else:
            target = _entry(seed.role, ROLE_STATUS_ACCEPTED, seed.source_ref, moment)
        plan.changes.append(
            {
                "page_id": str(page.pk),
                "slug": page.slug,
                "title": page.title,
                "role": target["role"],
                "status": target["status"],
                "source_ref": target["source_ref"],
                "entry": target,
            }
        )
    return plan


def apply_backfill(organization: Any, plan: BackfillPlan, *, using: str | None = None) -> int:
    """Write a plan. Creates no row; it only adds to ``roles`` on pages that already exist.

    The page is read again under a lock. If a person or a signal gave it a role since the
    plan was made, the page is skipped.
    """

    alias = using or current_tenant_db_alias()
    written = 0
    with transaction.atomic(using=alias):
        for change in plan.changes:
            page = (
                BrainPage.all_objects.using(alias)
                .select_for_update()
                .get(pk=change["page_id"], organization=organization)
            )
            if _decided_by_person(page) or accepted_roles(page.roles):
                continue
            if change["status"] == ROLE_STATUS_PROPOSED and page.roles:
                continue
            page.roles = _roles_with_seed(page.roles, change["entry"])
            page.save(update_fields=["roles", "updated_at"])
            written += 1
    return written


def set_page_role(
    context: KnowledgeRequestContext,
    *,
    slug: str,
    role: str,
    reviewer_role: str | None,
) -> dict[str, Any]:
    """An administrator makes ``role`` the page's current accepted role.

    Roles that were current end now (``valid_to``) and stay in the list as history. A
    proposed entry is removed because the decision answers it. Calling it again with the
    same role changes nothing. ``unknown`` cannot be decided: it is the absence of a role.
    """

    _validate_context(context, write=True)
    brain_review._require_reviewer(context, reviewer_role)
    text = clean_term(role)
    if not is_valid_role(text) or text == "unknown":
        raise KnowledgeServiceError(
            "role must be one of "
            + ", ".join(r for r in ROLE_VOCABULARY if r != "unknown")
            + f" or a tenant: role of 1 to {TENANT_TERM_MAX} characters "
            "(lowercase letters, digits, - and _, on one line)"
        )
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        page = (
            BrainPage.objects.using(alias)
            .for_organization(context.organization_id)
            .select_for_update()
            .filter(slug=str(slug or "").strip(), status=BrainPage.Status.ACCEPTED)
            .first()
        )
        if page is None:
            raise KnowledgeNotFound("no accepted page with that slug")
        brain_review._require_native_page(context, page, using=alias)
        if page.page_type not in ROLE_PAGE_TYPES:
            raise KnowledgeServiceError("a role applies to an organization or a person page")
        now = timezone.now().astimezone(dt_timezone.utc).isoformat()
        entries = [dict(entry) for entry in (page.roles or []) if isinstance(entry, dict)]
        has_proposed = any(entry.get("status") == ROLE_STATUS_PROPOSED for entry in entries)
        if accepted_roles(entries) == [text] and not has_proposed:
            return {
                "slug": page.slug,
                "page_id": str(page.id),
                "roles": [text],
                "changed": False,
            }
        kept: list[dict[str, Any]] = []
        for entry in entries:
            if entry.get("status") == ROLE_STATUS_PROPOSED:
                continue
            if entry["role"] != text and accepted_roles([entry]):
                entry["valid_to"] = now
            kept.append(entry)
        if text not in accepted_roles(kept):
            kept.append(_entry(text, ROLE_STATUS_ACCEPTED, f"{HUMAN_PREFIX}{context.actor_id}", now))
        page.roles = kept
        page.save(update_fields=["roles", "updated_at"])
        brain_reads.clear_role_term_cache()
        return {"slug": page.slug, "page_id": str(page.id), "roles": accepted_roles(page.roles), "changed": True}


__all__ = [
    "BackfillPlan",
    "ROLE_PAGE_TYPES",
    "RoleSeed",
    "apply_backfill",
    "competitor_records",
    "plan_backfill",
    "seed_for_page",
    "set_page_role",
]
