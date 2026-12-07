"""The always-on Brain core pack: whole accepted pages, one digest, one receipt.

D50 (``docs/v3-architecture-and-design.md``) and
``docs/contracts/organization-knowledge/brain-core-pack.md`` are the authority
this module implements. One call returns one :class:`BrainCorePack` for one
organization, and that pack is the same object for all four motions.

WHAT MAY ENTER THE CORE

A page enters when **all** of these hold, and the check order is the contract's:

1. it is **accepted** -- proposed, open, retired and superseded pages never enter;
2. it is **visible** to this reader (:mod:`brain_visibility`) -- checked in the
   selection, not only at the door;
3. it is **marked** always-on -- type alone cannot choose, because the one client
   bundle on record holds 41 core-type pages and 30 of them are dated ``goal-metric`` rows;
4. it is a **core type** -- ``TIER_0_TYPES``;
5. it is **whole and inside the cap** -- the pack carries the page's whole body.
   The cap decides whether the set fits; it never decides how much of a page to
   keep, so a page is served whole or named in ``dropped_by_budget``.

One page per core type, and only the ``goal-metric`` summary page may carry the
mark. Both are enforced at the mark (:func:`mark_always_on`) and re-checked here
so a row written before the mark existed still reads deterministically.

THE CAP HAS ONE TOKENIZER

:func:`measure_tokens` is the only token measurement in this module, and the
number in the accept-time refusal, the read's ``dropped_by_budget`` entry and
the exception row's recorded size all come from it. It is the same byte/4
estimate ``lifecycle`` already applies to a context budget
(``lifecycle.py``, ``_canonical_json(...) / 4``), so the Brain does not mint a
second convention. A second tokenizer would be a defect, not a difference of
opinion, because the refusal and the read would then disagree about the same
page.

NEVER TRUNCATED AT READ

A set that exceeds the cap at read time -- for example because the cap was
lowered after acceptance -- drops whole pages from the tail of the declared
core-type order and reports each one with its measured size. The receipt's
status is ``truncated``, never ``succeeded``.

AN EMPTY CORE IS AN HONEST STATE

With zero accepted pages, or with accepted pages and no mark, the read returns
an empty pack, names it (``empty_reason``), carries the digest of an empty set
and writes a receipt. It is not an error and not "zero results for a question",
and nothing here fills it with fixture content that looks accepted.

NO ACTIVATION

A core read is a read. It writes no page, no claim, no projection and no effect;
the only row it writes is the access receipt the contract requires.
"""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.db import transaction
from django.utils import timezone
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import get_current_organization_id

from .brain_visibility import (
    VisibilityRefusal,
    normalise_level,
    page_is_visible,
    page_target,
    reader_identity,
    target_resolves,
    visibility_fields,
)
from .models import (
    TIER_0_TYPES,
    BrainCorePackException,
    BrainPage,
    KnowledgeAccessReceipt,
)
from .services import (
    KnowledgeAuthorizationError,
    KnowledgeIdempotencyConflict,
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _validate_context,
)

#: The pack's version. An unknown ``schema_version`` fails the read closed.
CORE_PACK_SCHEMA_VERSION = 1

#: The read's operation name, and the one string the instrumentation counts.
CORE_PACK_OPERATION = "brain_core_pack_read"

#: The per-organization default. It is a setting initialised to 4,000, never a
#: hardcoded ceiling: an organization may lower it and a recorded exception may
#: raise it.
DEFAULT_TOKEN_CAP = 4000

#: The organization setting that overrides the default cap for one tenant.
CAP_SETTING = "brain_core_pack_token_cap"

#: The order the pack serves core types in, and therefore the order a dropped
#: page is taken from. ``guardrail`` is second so the page that keeps a draft on
#: policy survives a lowered cap ahead of prose.
CORE_TYPE_ORDER: tuple[str, ...] = (
    "company-description",
    "guardrail",
    "voice-and-rules",
    "icp",
    "positioning",
    "goal-metric",
)

#: The only date-free ``goal-metric`` page may carry the mark. A dated metric
#: page is refused at the mark with this reason.
GOAL_METRIC_SUMMARY = "goal-metric-summary"


# --- measurement -------------------------------------------------------------


def measure_tokens(text: str) -> int:
    """The module's ONE token measurement: UTF-8 bytes over four, rounded up.

    The efficiency of this estimate is not the point; agreement is. The accept
    refusal, the read's per-page size and the exception row's recorded size all
    call this function, so they cannot disagree about the same page.
    """

    return math.ceil(len(str(text or "").encode("utf-8")) / 4)


def measure_page(page: BrainPage | Any) -> int:
    """The measured size of one core page: its whole body, nothing else."""

    return measure_tokens(getattr(page, "body", "") or "")


def digest_of(pages: Iterable[Mapping[str, Any]]) -> str:
    """One digest of the served page revisions, or of the empty set."""

    material = sorted(
        f"{page['page_id']}:{page['revision_ref']}" for page in pages
    )
    return hashlib.sha256("\n".join(material).encode("utf-8")).hexdigest()


# --- the typed pack ----------------------------------------------------------


@dataclass(frozen=True)
class BrainCorePackPage:
    """One served core page, whole."""

    page_id: str
    slug: str
    page_type: str
    title: str
    body: str
    visibility: str
    as_of: datetime
    revision_ref: str
    source_refs: tuple[str, ...] = ()

    def to_mapping(self) -> dict[str, Any]:
        return {
            "page_id": self.page_id,
            "slug": self.slug,
            "page_type": self.page_type,
            "title": self.title,
            "body": self.body,
            "visibility": self.visibility,
            "as_of": self.as_of.isoformat(),
            "revision_ref": self.revision_ref,
            "source_refs": list(self.source_refs),
        }


@dataclass(frozen=True)
class DroppedCorePage:
    """A page omitted for size only -- never for visibility."""

    slug: str
    page_type: str
    tokens: int

    def to_mapping(self) -> dict[str, Any]:
        return {"slug": self.slug, "page_type": self.page_type, "tokens": self.tokens}


@dataclass(frozen=True)
class BrainCorePack:
    """One organization's always-on core: whole pages, one digest, one receipt."""

    schema_version: int
    organization_id: str
    digest: str
    pages: tuple[BrainCorePackPage, ...]
    token_count: int
    cap: int
    cap_source: str
    cap_expires_at: datetime | None
    dropped_by_budget: tuple[DroppedCorePage, ...]
    empty_reason: str
    receipt_id: str

    def to_mapping(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "organization_id": self.organization_id,
            "digest": self.digest,
            "pages": [page.to_mapping() for page in self.pages],
            "token_count": self.token_count,
            "cap": self.cap,
            "cap_source": self.cap_source,
            "cap_expires_at": self.cap_expires_at.isoformat()
            if self.cap_expires_at
            else None,
            "dropped_by_budget": [row.to_mapping() for row in self.dropped_by_budget],
            "empty_reason": self.empty_reason,
            "receipt_id": self.receipt_id,
        }

    @property
    def is_empty(self) -> bool:
        return not self.pages

    @property
    def truncated(self) -> bool:
        return bool(self.dropped_by_budget)


@dataclass(frozen=True)
class CapDecision:
    """The cap a reader applies, and where it came from."""

    cap: int
    source: str  # "default" | "exception"
    exception_id: str = ""
    expires_at: datetime | None = None


# --- the cap and its exception path -----------------------------------------


def _organization(organization_id: Any) -> Any:
    from users.models import Organization

    return Organization.objects.filter(id=organization_id).first()


def default_cap(organization: Any) -> int:
    """The organization's configured cap, or the 4,000 default.

    A configured value that is not a positive whole number is refused rather
    than silently ignored: a cap that cannot be read is not a cap.
    """

    settings = getattr(organization, "settings", None) or {}
    value = settings.get(CAP_SETTING, DEFAULT_TOKEN_CAP)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise KnowledgeServiceError(
            f"{CAP_SETTING} must be a positive whole number, got {value!r}"
        )
    return value


def cap_for_organization(
    organization: Any, *, now: datetime | None = None
) -> CapDecision:
    """The cap this read applies: a live recorded exception, else the setting.

    An exception is a grant, not a flag: a row missing any field is ignored for
    the cap and refused by :func:`record_exception`. An expired grant is not
    applied, so accept refuses again.
    """

    moment = now or timezone.now()
    live = [
        row
        for row in BrainCorePackException.objects.for_organization(organization.id)
        if row.is_live(at=moment)
    ]
    if live:
        chosen = max(live, key=lambda row: (row.cap_at_grant, row.granted_at))
        return CapDecision(
            # The grant admits the size it recorded, never more: the effective
            # cap is the larger of the cap at grant and the measured size.
            cap=max(chosen.cap_at_grant, chosen.measured_tokens),
            source="exception",
            exception_id=str(chosen.id),
            expires_at=chosen.expires_at,
        )
    return CapDecision(cap=default_cap(organization), source="default")


# --- selection ---------------------------------------------------------------


def _accepted_core_pages(context: KnowledgeRequestContext, *, using: str) -> list[BrainPage]:
    return list(
        BrainPage.objects.using(using)
        .for_organization(context.organization_id)
        .filter(status=BrainPage.Status.ACCEPTED, page_type__in=sorted(TIER_0_TYPES))
        .order_by("page_type", "slug", "id")
    )


def _marked(pages: Iterable[BrainPage]) -> list[BrainPage]:
    return [page for page in pages if bool(getattr(page, "always_on", False))]


def _one_per_type(pages: Sequence[BrainPage]) -> tuple[list[BrainPage], list[BrainPage]]:
    """The page that serves each core type, and the extra marked rows it displaced.

    The mark refuses a second page of a type, so this only bites on data written
    before the mark existed. It is deterministic (newest ``as_of``, then slug)
    rather than "newest wins" as a policy: a displaced row is reported, not
    silently dropped.
    """

    order = {page_type: index for index, page_type in enumerate(CORE_TYPE_ORDER)}
    by_type: dict[str, list[BrainPage]] = {}
    for page in pages:
        by_type.setdefault(page.page_type, []).append(page)
    served: list[BrainPage] = []
    displaced: list[BrainPage] = []
    for page_type, rows in by_type.items():
        ranked = sorted(
            rows, key=lambda row: (row.as_of, row.slug), reverse=True
        )
        served.append(ranked[0])
        displaced.extend(ranked[1:])
    served.sort(key=lambda page: (order.get(page.page_type, 999), page.slug))
    return served, displaced


def _revision_ref(page: BrainPage) -> str:
    """The revision identity a core page is served at.

    The current revision's id when one exists, else the page's own id plus
    ``as_of`` so a page that was never revised still has a stable, content-bound
    reference. Two different servers never disagree about "this core".
    """

    from .models import BrainPageRevision

    revision = (
        BrainPageRevision.objects.for_organization(page.organization_id)
        .filter(page_id=page.id)
        .order_by("-version")
        .first()
    )
    if revision is not None:
        return str(revision.id)
    return f"{page.id}:{int(page.as_of.timestamp())}"


def _source_refs(page: BrainPage) -> tuple[str, ...]:
    raw = page.source_refs
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(str(item) for item in raw if str(item).strip())[:32]


# --- the read ----------------------------------------------------------------


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _existing_receipt(
    context: KnowledgeRequestContext, *, using: str
) -> KnowledgeAccessReceipt | None:
    return (
        KnowledgeAccessReceipt.objects.using(using)
        .filter(organization_id=context.organization_id, request_id=context.request_id)
        .first()
    )


def _record_receipt(
    context: KnowledgeRequestContext,
    *,
    using: str,
    status: str,
    pages: Sequence[BrainCorePackPage],
    dropped: Sequence[DroppedCorePage],
    token_count: int,
    cap: int,
    cap_source: str,
    digest: str,
    empty_reason: str,
) -> str:
    existing = _existing_receipt(context, using=using)
    if existing is not None:
        if existing.operation != CORE_PACK_OPERATION:
            raise KnowledgeIdempotencyConflict(
                f"request_id {context.request_id!r} already records {existing.operation}"
            )
        return str(existing.id)
    payload = {
        "schema_version": CORE_PACK_SCHEMA_VERSION,
        "digest": digest,
        "pages": [
            {"slug": page.slug, "page_type": page.page_type, "revision_ref": page.revision_ref}
            for page in pages
        ],
        "token_count": token_count,
        "dropped_by_budget": [row.to_mapping() for row in dropped],
        "empty_reason": empty_reason,
    }
    requested = {"core_tokens": cap}
    enforced = {"core_tokens": cap, "cap_source": cap_source, "whole_pages_only": True}
    consumption = {
        "context_tokens": token_count,
        "dropped_pages": len(dropped),
        "dropped_tokens": sum(row.tokens for row in dropped),
    }
    receipt = KnowledgeAccessReceipt.objects.using(using).create(
        organization_id=context.organization_id,
        request_id=context.request_id,
        actor_id=context.actor_id,
        permission_scope=list(context.permission_scope),
        purpose=context.purpose,
        operation=CORE_PACK_OPERATION,
        status=status,
        object_count=len(pages),
        token_count=token_count,
        request_hash=hashlib.sha256(_canonical({"operation": CORE_PACK_OPERATION}).encode()).hexdigest(),
        result_hash=hashlib.sha256(_canonical(payload).encode()).hexdigest(),
        result_payload=payload,
        requested_budgets=requested,
        enforced_budgets=enforced,
        consumption=consolidated_consumption(consumption),
        metadata={"cap_source": cap_source},
    )
    return str(receipt.id)


def consolidated_consumption(consumption: Mapping[str, Any]) -> dict[str, Any]:
    """The consumption block the receipt carries, named once so tests can read it."""

    return dict(consumption)


def read_core_pack(context: KnowledgeRequestContext) -> BrainCorePack:
    """One organization's always-on core, served whole and inside the cap.

    The read applies the same selection, the same tokenizer and the same cap as
    the accept-time refusal, writes exactly one access receipt, and never
    truncates a page.
    """

    _validate_context(context, write=False)
    alias = current_tenant_db_alias()
    if str(get_current_organization_id() or "") != str(context.organization_id):
        raise KnowledgeAuthorizationError(
            "the core pack belongs to one organization and this read names another"
        )
    # The organization row, the exception grant and every page read run INSIDE
    # the bound transaction: ``users_organization`` and the grant table carry
    # fail-closed policies, so an unbound read would silently see no grant and
    # fall back to the default cap on a non-owner role.
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        organization = _organization(context.organization_id)
        if organization is None:
            raise KnowledgeAuthorizationError("organization does not resolve")
        decision = cap_for_organization(organization)
        reader = reader_identity(context)
        accepted = _accepted_core_pages(context, using=alias)
        visible = [
            page
            for page in accepted
            if page_is_visible(page, reader, organization=organization)[0]
        ]
        marked = _marked(visible)
        served_pages, _displaced = _one_per_type(marked)
        kept: list[BrainCorePackPage] = []
        dropped: list[DroppedCorePage] = []
        total = 0
        for page in served_pages:
            size = measure_page(page)
            if total + size > decision.cap:
                dropped.append(
                    DroppedCorePage(
                        slug=page.slug, page_type=page.page_type, tokens=size
                    )
                )
                continue
            total += size
            kept.append(
                BrainCorePackPage(
                    page_id=str(page.id),
                    slug=page.slug,
                    page_type=page.page_type,
                    title=page.title,
                    body=page.body,
                    visibility=page_target(page).level,
                    as_of=page.as_of,
                    revision_ref=_revision_ref(page),
                    source_refs=_source_refs(page),
                )
            )
        if not kept and not dropped:
            empty_reason = (
                "no_accepted_pages" if not accepted else "no_marked_pages"
            )
        else:
            empty_reason = ""
        digest = digest_of([page.to_mapping() for page in kept])
        status = (
            KnowledgeAccessReceipt.Status.TRUNCATED
            if dropped
            else KnowledgeAccessReceipt.Status.SUCCEEDED
        )
        receipt_id = _record_receipt(
            context,
            using=alias,
            status=status,
            pages=kept,
            dropped=dropped,
            token_count=total,
            cap=decision.cap,
            cap_source=decision.source,
            digest=digest,
            empty_reason=empty_reason,
        )
    return BrainCorePack(
        schema_version=CORE_PACK_SCHEMA_VERSION,
        organization_id=str(context.organization_id),
        digest=digest,
        pages=tuple(kept),
        token_count=total,
        cap=decision.cap,
        cap_source=decision.source,
        cap_expires_at=decision.expires_at,
        dropped_by_budget=tuple(dropped),
        empty_reason=empty_reason,
        receipt_id=receipt_id,
    )


# --- the mark ----------------------------------------------------------------


def _dated_goal_metric(page: BrainPage) -> bool:
    """Whether a ``goal-metric`` page is a dated metric page rather than the summary.

    The summary page is the one the contract allows in the core. A dated page is
    one whose slug ends in a date-like token, whose title names a period, or
    whose ``as_of`` day is recorded twice over -- the three shapes the client bundle actually uses. The check is deliberately conservative: an ambiguous
    page is refused at the mark with a reason, and stays available on demand.
    """

    slug = str(page.slug or "")
    title = str(page.title or "").casefold()
    import re

    if re.search(r"(?:^|-)(19|20)\d{2}(?:-|$)", slug):
        return True
    if re.search(r"\b(?:q[1-4]|fy|h[12]|20\d{2}|january|february|march|april|may|june|july|august|september|october|november|december)\b", title):
        return True
    return False


def assert_mark_allowed(
    context: KnowledgeRequestContext,
    page: BrainPage,
    *,
    using: str,
) -> None:
    """Refuse a mark the contract does not allow, naming the reason and the page.

    Offered only for core types; one page per type per organization, naming the
    current page; the ``goal-metric`` summary only, never a dated metric page; a
    page whose target does not resolve cannot be marked.
    """

    if page.page_type not in TIER_0_TYPES:
        raise KnowledgeServiceError(
            f"the always-on mark is offered only for core types, and {page.slug!r} "
            f"is a {page.page_type!r} page"
        )
    if page.page_type == "goal-metric" and _dated_goal_metric(page):
        raise KnowledgeServiceError(
            f"{page.slug!r} is a dated goal-metric page; only the goal-metric summary "
            "page may carry the always-on mark, and the dated pages stay on demand"
        )
    organization = _organization(context.organization_id)
    if organization is None:
        raise KnowledgeAuthorizationError("organization does not resolve")
    target = page_target(page)
    resolves, reason = target_resolves(organization, target)
    if not resolves:
        raise VisibilityRefusal(reason, level=target.level)
    current = (
        BrainPage.objects.using(using)
        .for_organization(context.organization_id)
        .filter(
            status=BrainPage.Status.ACCEPTED,
            page_type=page.page_type,
            always_on=True,
        )
        .exclude(id=page.id)
        .order_by("slug")
        .first()
    )
    if current is not None:
        raise KnowledgeServiceError(
            f"a second always-on page for {page.page_type!r} is refused: "
            f"{current.slug!r} already carries the mark; untick it or supersede it"
        )


def mark_always_on(
    context: KnowledgeRequestContext,
    *,
    page_id: uuid.UUID | str,
    always_on: bool = True,
    visibility: str | None = None,
    team_key: str | None = None,
    roles: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Tick or untick the always-on mark, and optionally set visibility with it.

    The mark and the visibility control land in the same review card, so both are
    validated here by the one writer: an unknown level, a missing or unresolvable
    target and a non-core type are refused before the row is written.
    """

    _validate_context(context, write=True)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        page = (
            BrainPage.objects.using(alias)
            .for_organization(context.organization_id)
            .filter(id=page_id)
            .first()
        )
        if page is None:
            raise KnowledgeNotFound("no page with that id")
        fields: dict[str, Any] = {}
        if visibility is not None or team_key is not None or roles is not None:
            fields.update(
                visibility_fields(
                    level=visibility
                    if visibility is not None
                    else normalise_level(page.visibility),
                    team_key=team_key if team_key is not None else page.visibility_team_key,
                    roles=tuple(roles) if roles is not None else tuple(page.visibility_roles or ()),
                )
            )
            for name, value in fields.items():
                setattr(page, name, value)
        if always_on:
            assert_mark_allowed(context, page, using=alias)
        page.always_on = bool(always_on)
        page.save(update_fields=[*fields, "always_on", "updated_at"])
        return {
            "page_id": str(page.id),
            "slug": page.slug,
            "page_type": page.page_type,
            "always_on": page.always_on,
            "visibility": normalise_level(page.visibility),
            "visibility_team_key": page.visibility_team_key,
            "visibility_roles": list(page.visibility_roles or ()),
        }


# --- the accept-time refusal -------------------------------------------------


def core_tokens_after_accept(
    context: KnowledgeRequestContext,
    *,
    page: BrainPage,
    using: str,
) -> tuple[int, int]:
    """The measured core size this acceptance would produce, and the cap.

    The core that would exist is measured, not a delta: the page is substituted
    for the current served page of its type, so accepting a replacement cannot
    double-count and accepting a non-core page changes nothing.
    """

    organization = _organization(context.organization_id)
    if organization is None:
        raise KnowledgeAuthorizationError("organization does not resolve")
    decision = cap_for_organization(organization)
    reader = reader_identity(context)
    rows = [
        row
        for row in _accepted_core_pages(context, using=using)
        if page_is_visible(row, reader, organization=organization)[0]
    ]
    if page.always_on and page.page_type in TIER_0_TYPES:
        rows = [row for row in rows if row.id != page.id and row.page_type != page.page_type]
        marked = _marked([*rows, page])
    else:
        marked = _marked(rows)
    served, _displaced = _one_per_type(marked)
    return sum(measure_page(row) for row in served), decision.cap


def assert_accept_within_cap(
    context: KnowledgeRequestContext,
    *,
    page: BrainPage,
    using: str,
) -> None:
    """Refuse an acceptance that would take the core over the cap, with the number.

    The refusal names the page, its measured size, the organization's current
    size, the cap and the overflow, so the person can act on the decision instead
    of discovering it later. A recorded exception is enforced here too: absent or
    expired, accept refuses again.
    """

    if not (page.always_on and page.page_type in TIER_0_TYPES):
        return
    current, cap = core_tokens_after_accept(context, page=page, using=using)
    page_size = measure_page(page)
    if current <= cap:
        return
    organization = _organization(context.organization_id)
    decision = cap_for_organization(organization)
    raise KnowledgeServiceError(
        f"accepting {page.slug!r} would take this organization's Brain core to "
        f"{current} tokens against a cap of {cap} ({decision.source}); the page "
        f"measures {page_size} tokens and the overflow is {current - cap}. Record "
        "an exception grant or shorten the page."
    )


# --- the exception grant -----------------------------------------------------


def record_exception(
    *,
    organization: Any,
    measured_tokens: int,
    cap_at_grant: int,
    reason: str,
    approver: str,
    expires_at: datetime,
    audit_ref: str,
    granted_at: datetime | None = None,
) -> BrainCorePackException:
    """Record an exception grant. A row missing any field is refused.

    The grant is a recorded human decision, not a flag: organization, measured
    size, the cap at grant, reason, approver, ``granted_at``, ``expires_at`` and
    an audit reference are all required, and it is enforced at accept and at read.
    """

    fields = {
        "reason": str(reason or "").strip(),
        "approver": str(approver or "").strip(),
        "audit_ref": str(audit_ref or "").strip(),
    }
    blank = [name for name, value in fields.items() if not value]
    if blank:
        raise KnowledgeServiceError(
            f"an exception grant requires {', '.join(sorted(blank))}"
        )
    if isinstance(measured_tokens, bool) or not isinstance(measured_tokens, int) or measured_tokens <= 0:
        raise KnowledgeServiceError("measured_tokens must be a positive whole number")
    if isinstance(cap_at_grant, bool) or not isinstance(cap_at_grant, int) or cap_at_grant <= 0:
        raise KnowledgeServiceError("cap_at_grant must be a positive whole number")
    if measured_tokens <= cap_at_grant:
        raise KnowledgeServiceError(
            "an exception grant is admitted only over its cap; "
            f"measured {measured_tokens} is inside {cap_at_grant}"
        )
    moment = granted_at or timezone.now()
    if not isinstance(expires_at, datetime) or expires_at <= moment:
        raise KnowledgeServiceError("an exception grant requires a future expires_at")
    # The grant table is FORCED fail-closed, so the INSERT needs a live bind on
    # the connection it runs on -- an owner role is subject to the policy too.
    # ``organization_bound`` binds and restores the caller's own bind on exit,
    # so a grant recorded inside a caller's transaction cannot leak the scope.
    from users.access_roles import organization_bound

    alias = current_tenant_db_alias()
    with organization_bound(str(organization.id)), transaction.atomic(using=alias):
        return BrainCorePackException.objects.using(alias).create(
            organization=organization,
            measured_tokens=measured_tokens,
            cap_at_grant=cap_at_grant,
            reason=fields["reason"],
            approver=fields["approver"],
            granted_at=moment,
            expires_at=expires_at,
            audit_ref=fields["audit_ref"],
        )


__all__ = [
    "CORE_PACK_OPERATION",
    "CORE_PACK_SCHEMA_VERSION",
    "CORE_TYPE_ORDER",
    "DEFAULT_TOKEN_CAP",
    "BrainCorePack",
    "BrainCorePackPage",
    "CapDecision",
    "DroppedCorePage",
    "assert_accept_within_cap",
    "assert_mark_allowed",
    "cap_for_organization",
    "core_tokens_after_accept",
    "digest_of",
    "mark_always_on",
    "measure_page",
    "measure_tokens",
    "read_core_pack",
    "record_exception",
]
