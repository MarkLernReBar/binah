"""The Company Brain read boundary: accepted pages and claims only.

Agents propose; a person accepts (see :mod:`brain_review`). Only accepted pages
count as knowledge, so every read that feeds an answer or generated copy goes
through this module and nothing else. The filter lives here, at the one door,
instead of at each caller:

* a page is readable only when ``BrainPage.status == "accepted"``;
* a claim is readable only when its own status is accepted AND its page is
  accepted, so a claim cannot leak through a page that was dismissed or is still
  proposed, and a proposed claim on an accepted page stays out until reviewed;
* proposed, open and dismissed rows are never returned, not even when asked for
  by id or slug (the answer is "not found", the same as an absent page).

The review queue is the only reader of unaccepted rows, and it lives in
:mod:`brain_review`, which never feeds an answer.
"""

from __future__ import annotations

import difflib
import logging
import re
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Iterable, Literal, Mapping, TypedDict

from django.db import transaction
from django.db.models import Case, F, IntegerField, Q, Subquery, TextField, Value, When
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce, Lower
from django.db.models.lookups import Contains
from django.utils import timezone
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import get_current_organization_id

from .brain_category import CATEGORY_CRITERIA
from .brain_ontology import ROLE_VOCABULARY, accepted_roles, is_tenant_term
from .graph_snapshot import _claim_statement, _display_name, _eligible_projections
from .identity_access import _authorized_projections
from .models import (
    BRAIN_PAGE_TYPES,
    AcceptedKnowledgeRevision,
    BrainClaim,
    BrainPage,
    BrainPageEdit,
    BrainPageRevision,
    BrainReviewDecision,
    KnowledgeObject,
)
from .reflection_dependencies import candidate_inputs_available
from .services import (
    KnowledgeAuthorizationError,
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _validate_context,
)

logger = logging.getLogger(__name__)

MAX_SEARCH_RESULTS = 50
MAX_QUERY_CHARS = 200
SEARCH_SCAN_BATCH = 200

#: Request purposes that opt a native accepted-search answer into the always-on Brain
#: Core Pack append (Tier-0 pages with ``always_on=True``, goal-metric summary included,
#: dated goal-metric rows excluded). One entry per D50 motion: Aria Co-Pilot answers,
#: Sequence Builder grounding, Research-stage grounding, and Content Generation grounding.
#: The append still requires ``organization.settings["brain_core_pack_in_drafts"] is True``
#: on the reading org; this set gates *which call sites* get the append, not which orgs.
CORE_PACK_SEARCH_PURPOSES: frozenset[str] = frozenset(
    {
        "aria_company_knowledge_answer",
        "sequence_builder_brain_grounding",
        "research_stage_brain_grounding",
        "content_generation_brain_grounding",
    }
)
#: The phrase scan reads at most this many batches of CANDIDATE pages (see
#: :func:`_phrase_candidates`), so its statements and rows read are bounded no matter how
#: large the Brain is. Candidates are the pages the database already found holding the
#: phrase, plus every source-backed page (its text is derived, not stored); the cap can only
#: bind when more than ``SEARCH_SCAN_BATCH * SEARCH_MAX_SCAN_BATCHES`` such pages precede the
#: last match in ``(page_type, slug, id)`` order.
SEARCH_MAX_SCAN_BATCHES = 5


class SearchRows(list):
    """Search rows plus whether the phrase scan stopped at its batch cap with candidates unread.

    A plain ``list`` to every existing caller. When ``scan_bounded`` is true, "no more rows"
    means "none found in the pages read", not "none exist", and a caller that words an empty
    answer must say so.
    """

    scan_bounded: bool = False


@dataclass(frozen=True)
class _SourceClaimView:
    id: uuid.UUID
    text: str
    source_ref: str
    observed_at: datetime


@dataclass(frozen=True)
class _SourcePageView:
    title: str
    as_of: datetime
    claim: _SourceClaimView


@dataclass(frozen=True)
class _LinkedSourceClaim:
    id: uuid.UUID
    page_id: uuid.UUID
    revision_id: uuid.UUID
    status: str


def _native_page_available(
    context: KnowledgeRequestContext,
    page: BrainPage,
    *,
    evidence_by_revision: Mapping[uuid.UUID, list[uuid.UUID] | None] | None = None,
) -> bool:
    from .business_pages import authorize_sources

    try:
        authorize_sources(
            context,
            page.business_metadata,
            historical=True,
            evidence_by_revision=evidence_by_revision,
        )
    except KnowledgeAuthorizationError as exc:
        # Only the source verifier's explicit unavailable result is filterable.
        # Scope failures and other authorization errors must still abort the read.
        if type(exc) is not KnowledgeAuthorizationError or str(exc) != (
            "A cited source is unavailable or could not be completely verified."
        ):
            raise
        return False
    return True


#: A page recorded longer ago than this is flagged stale in the row an answer is built from.
STALE_AFTER_DAYS = 90


def _owner_label(page: BrainPage) -> str:
    """Who owns the page, in words an answer can say: an agent by name, a person as a team member."""

    ref = str(page.author_ref or "").strip()
    kind = str(page.author_kind or "").strip()
    if kind == "agent" and ref:
        return f"{ref} (agent)"
    if kind == "member":
        return "a team member"
    if ref.startswith(("brain-bundle:", "system:brain-bundle:")):
        return "Company Brain import"
    if kind == "system" or ref.startswith("system:"):
        return "Company Brain"
    return ref or kind or "unknown"


def _page_row(page: BrainPage, source: _SourcePageView | None = None) -> dict[str, Any]:
    as_of = source.as_of if source else page.as_of
    row = {
        "id": str(page.id),
        "slug": page.slug,
        "title": source.title if source else page.title,
        "page_type": page.page_type,
        "body": "" if source else page.body,
        **({"business_metadata": page.business_metadata} if source is None else {}),
        "as_of": as_of.isoformat(),
    }
    if source is None:
        # Provenance an answer states: when it was recorded, how old that is, who owns it.
        # A source-backed page keeps the row shape it always had.
        now = timezone.now()
        age_days = max(0, (now - as_of).days)
        ttl_days = (
            int(page.review_ttl)
            if getattr(page, "review_ttl", None) and int(page.review_ttl) > 0
            else STALE_AFTER_DAYS
        )
        last_verified = getattr(page, "last_verified", None)
        verified_age = (
            max(0, (now.date() - last_verified).days)
            if last_verified is not None
            else age_days
        )
        row["owner"] = _owner_label(page)
        row["age_days"] = age_days
        row["stale"] = verified_age > ttl_days
        row["always_on"] = bool(getattr(page, "always_on", False))
        from .brain_core_pack import _dated_goal_metric
        from .models import TIER_0_TYPES

        row["core_eligible"] = (
            page.page_type in TIER_0_TYPES
            and not (page.page_type == "goal-metric" and _dated_goal_metric(page))
        )
        # Accepted, current roles only. A proposed role or ``unknown`` is not knowledge.
        # A source-backed page has no role: its row keeps the shape it always had.
        row["roles"] = accepted_roles(page.roles)
        if getattr(page, "source_refs", None):
            row["source_refs"] = list(page.source_refs)
        if getattr(page, "confidence", ""):
            row["confidence"] = page.confidence
        if last_verified is not None:
            row["last_verified"] = last_verified.isoformat()
        if getattr(page, "review_ttl", None) is not None:
            row["review_ttl"] = int(page.review_ttl)
        if getattr(page, "supersedes", ""):
            row["supersedes"] = page.supersedes
        if isinstance(getattr(page, "facets", None), Mapping):
            if "decision_context" in page.facets:
                row["decision_context"] = page.facets["decision_context"]
            category = page.facets.get("knowledge_category")
            if isinstance(category, str) and category in CATEGORY_CRITERIA:
                row["category"] = category
        from .brain_knowledge_units import (
            EPISTEMIC_AGENT_RULES,
            build_canonical_question,
            build_state_key,
            compute_retrieval_popularity_30d,
            derive_epistemic_status,
            page_importance_weight,
            resolve_purpose,
        )

        ep_status = derive_epistemic_status(page)
        count_30d, sparkline_30d = compute_retrieval_popularity_30d(page, today=now.date())
        row["epistemic_status"] = ep_status
        row["agent_rule"] = EPISTEMIC_AGENT_RULES[ep_status]
        row["purpose"] = resolve_purpose(page)
        row["canonical_question"] = build_canonical_question(page)
        row["state_key"] = build_state_key(page)
        row["importance_weight"] = page_importance_weight(page)
        row["retrieval_count_30d"] = count_30d
        row["daily_sparkline_30d"] = sparkline_30d
    return row


def _claim_row(claim: BrainClaim, revision: BrainPageRevision | None = None) -> dict[str, Any]:
    """One claim; ``revision_id``/``revision_version`` name the revision that accepted it.

    Both are ``None`` for a claim with no acceptance decision (a backfilled claim).
    """

    return {
        "revision_id": str(revision.id) if revision else None,
        "revision_version": revision.version if revision else None,
        "id": str(claim.id),
        "text": claim.text,
        "source_ref": claim.source_ref,
        "observed_at": claim.observed_at.isoformat(),
        "confidence": claim.confidence,
    }


def _accepted_pages(context: KnowledgeRequestContext):
    return BrainPage.objects.for_organization(context.organization_id).filter(
        status=BrainPage.Status.ACCEPTED
    )


# --- visibility --------------------------------------------------------------
#
# D50 clause 4 and ``docs/contracts/organization-knowledge/brain-core-pack.md``
# make visibility a precondition of every public Brain read, not a cleanup after
# the first reader. The decision itself lives in ``brain_visibility``; these two
# helpers are how a reader applies it, so no reader grows its own copy of the
# rules and none can widen a scope by forgetting one.

#: Reasons that describe the PAGE's target rather than this reader's standing.
#: A page whose target does not resolve is refused with its named reason; a page
#: this reader simply may not see answers exactly as an absent page does, so the
#: read does not leak that it exists.
_TARGET_REASONS = frozenset(
    {
        "level_unknown",
        "team_key_missing",
        "team_key_unresolved",
        "visibility_roles_missing",
        "private_author_unresolved",
    }
)


def _visibility_scope(context: KnowledgeRequestContext):
    """The reader and the organization a visibility decision resolves against."""

    from users.models import Organization

    from .brain_visibility import reader_identity

    organization = Organization.objects.filter(id=context.organization_id).first()
    return reader_identity(context), organization


def _page_visible(page: BrainPage, reader, organization) -> bool:
    from .brain_visibility import page_is_visible

    if organization is None:
        return False
    return page_is_visible(page, reader, organization=organization)[0]


def _require_visible_page(page: BrainPage, reader, organization) -> BrainPage:
    """Refuse a page this reader may not see, naming the reason when it is the page's."""

    from .brain_visibility import page_is_visible

    if organization is None:
        raise KnowledgeAuthorizationError("organization does not resolve")
    visible, reason = page_is_visible(page, reader, organization=organization)
    if visible:
        return page
    if reason in _TARGET_REASONS or reason.startswith("visibility_role_undeclared"):
        raise KnowledgeAuthorizationError(f"page visibility {reason}")
    raise KnowledgeNotFound("no accepted page with that slug")


def _visible_rows(pages: Iterable[BrainPage], reader, organization) -> list[BrainPage]:
    """The pages of ``pages`` this reader may see, in the order given."""

    if organization is None:
        return []
    return [page for page in pages if _page_visible(page, reader, organization)]


def _accepted_claims(context: KnowledgeRequestContext):
    return BrainClaim.objects.for_organization(context.organization_id).filter(
        status=BrainClaim.Status.ACCEPTED, page__status=BrainPage.Status.ACCEPTED
    )


def _frozen_claim_ids(value: Any) -> set[uuid.UUID] | None:
    if not isinstance(value, list):
        return None
    found: set[uuid.UUID] = set()
    for row in value:
        if not isinstance(row, Mapping) or not row.get("id"):
            return None
        try:
            found.add(uuid.UUID(str(row["id"])))
        except (TypeError, ValueError):
            return None
    return found


def _source_backed_page_ids(
    context: KnowledgeRequestContext,
    *,
    using: str,
    page_ids: Iterable[uuid.UUID] | None = None,
    known_pages: list[BrainPage] | None = None,
) -> set[uuid.UUID]:
    """Pages whose current or frozen claims carry source lineage.

    An unresolved frozen claim is source-ambiguous, so it fails closed instead
    of being treated as native.
    """

    if known_pages is not None:
        scoped_ids = [page.id for page in known_pages]
        if not scoped_ids:
            return set()
        source_ids: set[uuid.UUID] = {
            page.id for page in known_pages if page.source_projection_id is not None
        }
    else:
        pages = BrainPage.objects.using(using).for_organization(context.organization_id)
        if page_ids is not None:
            pages = pages.filter(id__in=page_ids)
        scoped_ids = list(pages.values_list("id", flat=True))
        if not scoped_ids:
            return set()
        source_ids = set(
            pages.filter(source_projection_id__isnull=False).values_list("id", flat=True)
        )
    source_ids.update(
        BrainClaim.objects.using(using)
        .for_organization(context.organization_id)
        .filter(page_id__in=scoped_ids, source_revision_id__isnull=False)
        .values_list("page_id", flat=True)
    )
    revisions = list(
        BrainPageRevision.objects.using(using)
        .for_organization(context.organization_id)
        .filter(page_id__in=scoped_ids)
        .values_list("page_id", "claims")
    )
    referenced: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for page_id, claims in revisions:
        claim_ids = _frozen_claim_ids(claims)
        if claim_ids is None:
            source_ids.add(page_id)
        else:
            referenced[page_id].update(claim_ids)
    all_referenced = {claim_id for claim_ids in referenced.values() for claim_id in claim_ids}
    if not all_referenced:
        return source_ids
    current = {
        row["id"]: row
        for row in BrainClaim.objects.using(using)
        .for_organization(context.organization_id)
        .filter(id__in=all_referenced)
        .values("id", "page_id", "source_revision_id")
    }
    for page_id, claim_ids in referenced.items():
        if any(
            claim_id not in current
            or current[claim_id]["page_id"] != page_id
            or current[claim_id]["source_revision_id"] is not None
            for claim_id in claim_ids
        ):
            source_ids.add(page_id)
    return source_ids


def _source_views(
    context: KnowledgeRequestContext,
    pages: list[BrainPage],
    *,
    using: str,
    now: datetime,
) -> tuple[set[uuid.UUID], dict[uuid.UUID, _SourcePageView]]:
    """Return source classification and exact currently eligible source views."""

    page_ids = [page.id for page in pages]
    source_page_ids = _source_backed_page_ids(
        context, using=using, page_ids=page_ids, known_pages=pages
    )
    source_pages = [page for page in pages if page.id in source_page_ids]
    if not source_pages:
        return source_page_ids, {}
    claims_by_page: dict[uuid.UUID, list[_LinkedSourceClaim]] = defaultdict(list)
    for row in (
        BrainClaim.objects.using(using)
        .for_organization(context.organization_id)
        .filter(page_id__in=source_page_ids, source_revision_id__isnull=False)
        .values("id", "page_id", "source_revision_id", "status")
    ):
        claims_by_page[row["page_id"]].append(
            _LinkedSourceClaim(
                id=row["id"],
                page_id=row["page_id"],
                revision_id=row["source_revision_id"],
                status=row["status"],
            )
        )
    candidate_pages = {
        page.id: page
        for page in source_pages
        if page.source_projection_id is not None
        and len(claims_by_page[page.id]) == 1
        and claims_by_page[page.id][0].status == BrainClaim.Status.ACCEPTED
    }
    if not candidate_pages:
        return source_page_ids, {}
    revision_ids = [claims_by_page[page_id][0].revision_id for page_id in candidate_pages]
    projection_ids = [page.source_projection_id for page in candidate_pages.values()]
    eligible = _eligible_projections(context, using=using).filter(id__in=projection_ids)
    authorized = (
        _authorized_projections(context)
        .using(using)
        .filter(organization_id=context.organization_id, id__in=projection_ids)
    )
    revisions = (
        AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            id__in=revision_ids,
            projection_id__in=Subquery(eligible.values("id")),
            candidate__organization_id=context.organization_id,
            candidate__source_revision__organization_id=context.organization_id,
            candidate__source_revision__knowledge_object__organization_id=context.organization_id,
            candidate__source_revision__knowledge_object__status=KnowledgeObject.Status.ACTIVE,
            candidate__source_revision__knowledge_object__deleted_at__isnull=True,
        )
        .filter(projection_id__in=Subquery(authorized.values("id")))
        .filter(projection__current_revision_id=F("id"))
        .filter(
            Q(valid_until__isnull=True) | Q(valid_until__gt=now),
            Q(candidate__source_revision__knowledge_object__retention_until__isnull=True)
            | Q(candidate__source_revision__knowledge_object__retention_until__gt=now),
            candidate__source_revision__knowledge_object__current_revision_id=F(
                "candidate__source_revision_id"
            ),
        )
        .select_related("projection", "candidate__source_revision__knowledge_object")
    )
    by_revision = {row.id: row for row in revisions}
    views: dict[uuid.UUID, _SourcePageView] = {}
    for page_id, page in candidate_pages.items():
        claim = claims_by_page[page_id][0]
        revision = by_revision.get(claim.revision_id)
        if revision is None or revision.projection_id != page.source_projection_id:
            continue
        if not candidate_inputs_available(context, revision.candidate):
            continue
        statement = _claim_statement(revision.payload, revision.projection.subject_ref)
        if not statement:
            continue
        source = revision.candidate.source_revision.knowledge_object
        views[page_id] = _SourcePageView(
            title=_display_name(revision.payload, revision.projection.subject_ref),
            as_of=revision.as_of,
            claim=_SourceClaimView(
                id=claim.id,
                text=statement,
                source_ref=f"{source.provider_key}:{source.source_ref}"[:512],
                observed_at=revision.as_of,
            ),
        )
    return source_page_ids, views


def _visible_page(
    context: KnowledgeRequestContext, *, slug: str, using: str, now: datetime
) -> tuple[BrainPage, _SourcePageView | None]:
    page = _accepted_pages(context).using(using).filter(slug=str(slug or "").strip()).first()
    if page is None:
        raise KnowledgeNotFound("no accepted page with that slug")
    return _authorize_accepted_page(context, page, using=using, now=now)


def _authorize_accepted_page(
    context: KnowledgeRequestContext, page: BrainPage, *, using: str, now: datetime
) -> tuple[BrainPage, _SourcePageView | None]:
    reader, organization = _visibility_scope(context)
    _require_visible_page(page, reader, organization)
    source_ids, source_views = _source_views(context, [page], using=using, now=now)
    if page.id in source_ids:
        source = source_views.get(page.id)
        if source is None:
            raise KnowledgeNotFound("no accepted page with that slug")
        return page, source
    from .business_pages import authorize_sources
    authorize_sources(context, page.business_metadata, historical=True)
    return page, None


def _preload_native_page_sources(
    memo_context: KnowledgeRequestContext,
    native_pages: list[BrainPage],
    *,
    using: str,
) -> dict[uuid.UUID, list[uuid.UUID] | None]:
    from ._wiki_catalog_sources import (
        Budget,
        ClaimMeta,
        claim_metadata_rows,
        evidence_index,
        request_memo,
    )
    from .business_pages import parse_metadata

    all_source_ids: list[uuid.UUID] = []
    seen_ids: set[uuid.UUID] = set()
    for page in native_pages:
        if page.business_metadata is None:
            continue
        metadata = parse_metadata(page.business_metadata)
        if metadata is None:
            continue
        for source in metadata.sources:
            uid = uuid.UUID(source)
            if uid not in seen_ids:
                seen_ids.add(uid)
                all_source_ids.append(uid)
    if not all_source_ids:
        return {}

    conn = transaction.get_connection(using)
    if conn.vendor == "postgresql":
        with transaction.atomic(using=using):
            with conn.cursor() as cursor:
                cursor.execute("SELECT current_setting('jit')")
                previous_jit = cursor.fetchone()[0]
                cursor.execute("SELECT set_config('jit', 'off', true)")
            raw_rows = list(
                claim_metadata_rows(memo_context, historical=True)
                .filter(id__in=all_source_ids)
                .order_by()
            )
            # Restore only on normal exit: on any exception Postgres rolls back
            # the savepoint and reverts transaction-local set_config automatically.
            with conn.cursor() as cursor:
                cursor.execute("SELECT set_config('jit', %s, true)", [previous_jit])
    else:
        raw_rows = list(
            claim_metadata_rows(memo_context, historical=True)
            .filter(id__in=all_source_ids)
            .order_by()
        )

    found: dict[uuid.UUID, ClaimMeta] = {}
    for row in raw_rows:
        meta = ClaimMeta.model_validate(row)
        found[meta.id] = meta

    claim_memo = request_memo(memo_context, "claim_metadata")
    if claim_memo is not None:
        for uid in all_source_ids:
            claim_memo[(uid, True)] = found.get(uid)

    source_revision_ids = [meta.source_revision_id for meta in found.values()]
    return evidence_index(memo_context, source_revision_ids, Budget())


def list_accepted_pages(
    context: KnowledgeRequestContext,
    *,
    page_type: str = "",
    page_types: Sequence[str] | None = None,
    epistemic_status: str = "",
) -> list[dict[str, Any]]:
    """Every accepted page of the organization, optionally filtered by type(s) or epistemic_status."""

    _validate_context(context, write=False)
    requested_types: tuple[str, ...] | None = None
    if page_types is not None:
        if isinstance(page_types, (str, bytes)):
            raise ValueError("page_types must be a sequence of page type strings")
        if page_type:
            raise ValueError("Specify page_type or page_types, not both")
        requested_types = tuple(page_types)
        if not requested_types:
            return []
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        pages = _accepted_pages(context).using(alias)
        if requested_types is not None:
            pages = pages.filter(page_type__in=requested_types)
        elif page_type:
            pages = pages.filter(page_type=page_type)
        reader, organization = _visibility_scope(context)
        page_rows = _visible_rows(list(pages), reader, organization)
        source_ids, source_views = _source_views(
            context, page_rows, using=alias, now=timezone.now()
        )
        from ._wiki_catalog_sources import enable_request_memo

        memo_context = enable_request_memo(replace(context))
        native_pages = [page for page in page_rows if page.id not in source_ids]
        evidence_by_revision = _preload_native_page_sources(
            memo_context, native_pages, using=alias
        )
        rows = [
            _page_row(page, source_views.get(page.id))
            for page in page_rows
            if (
                page.id in source_views
                if page.id in source_ids
                else _native_page_available(
                    memo_context, page, evidence_by_revision=evidence_by_revision
                )
            )
        ]
        if epistemic_status:
            rows = [r for r in rows if r.get("epistemic_status") == epistemic_status]
        return rows


def read_accepted_page(context: KnowledgeRequestContext, *, slug: str) -> dict[str, Any]:
    """One accepted page with its accepted claims; anything else is not found."""

    _validate_context(context, write=False)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        page, source = _visible_page(context, slug=slug, using=alias, now=timezone.now())
        return _accepted_page_payload(context, page, source)


def read_accepted_page_by_id(
    context: KnowledgeRequestContext, *, page_id: str
) -> Mapping[str, object]:
    """Read the exact accepted page identity through the canonical read policy."""

    _validate_context(context, write=False)
    try:
        identity = uuid.UUID(page_id)
    except ValueError as exc:
        raise KnowledgeNotFound("no accepted page with that id") from exc
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        page = _accepted_pages(context).using(alias).filter(id=identity).first()
        if page is None:
            raise KnowledgeNotFound("no accepted page with that id")
        page, source = _authorize_accepted_page(
            context, page, using=alias, now=timezone.now()
        )
        return _accepted_page_payload(context, page, source)


def _accepted_page_payload(
    context: KnowledgeRequestContext, page: BrainPage, source: _SourcePageView | None
) -> dict[str, object]:
    if source is not None:
        return {**_page_row(page, source), "claims": [_source_claim_row(source)]}
    claims = list(_accepted_claims(context).filter(page=page))
    decisions = (
        BrainReviewDecision.objects.for_organization(context.organization_id)
        .filter(
            claim_id__in=[claim.id for claim in claims],
            outcome=BrainReviewDecision.Outcome.ACCEPTED,
        )
        .select_related("revision")
    )
    revision_by_claim = {d.claim_id: d.revision for d in decisions}
    return {
        **_page_row(page),
        "claims": [_claim_row(claim, revision_by_claim.get(claim.id)) for claim in claims],
    }


def _source_claim_row(source: _SourcePageView) -> dict[str, Any]:
    return {
        "revision_id": None,
        "revision_version": None,
        "id": str(source.claim.id),
        "text": source.claim.text,
        "source_ref": source.claim.source_ref,
        "observed_at": source.claim.observed_at.isoformat(),
        "confidence": "",
    }


def read_accepted_pages(
    context: KnowledgeRequestContext, *, slugs: Iterable[str]
) -> list[dict[str, Any]]:
    """Each page of ``slugs``, in order, exactly as :func:`read_accepted_page` returns it.

    The same doors as the single read, applied to the whole set at once: accepted pages
    only, the reader's visibility, the source-backed view, the cited-source check of a
    native page, and accepted claims of accepted pages only. It raises what the single
    read raises for the first slug the single read would refuse, so a caller that looped
    over :func:`read_accepted_page` sees the same answer and the same refusal.

    The statement count does not grow with the number of slugs: one page read, one
    visibility scope, one source classification, one claim read and one decision read
    serve the whole set. What still costs per page is what the single read also costs per
    page and cannot be batched without changing its rules: a ``private`` or ``team``
    page's visibility lookup, and a native page's cited business sources.
    """

    wanted = [str(slug or "").strip() for slug in slugs]
    _validate_context(context, write=False)
    if not wanted:
        return []
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        now = timezone.now()
        by_slug = {
            page.slug: page
            for page in _accepted_pages(context).using(alias).filter(slug__in=set(wanted))
        }
        reader, organization = _visibility_scope(context)
        source_ids, source_views = _source_views(
            context, list(by_slug.values()), using=alias, now=now
        )
        from .business_pages import authorize_sources

        ordered: list[tuple[BrainPage, _SourcePageView | None]] = []
        for slug in wanted:
            page = by_slug.get(slug)
            if page is None:
                raise KnowledgeNotFound("no accepted page with that slug")
            _require_visible_page(page, reader, organization)
            if page.id in source_ids:
                source = source_views.get(page.id)
                if source is None:
                    raise KnowledgeNotFound("no accepted page with that slug")
                ordered.append((page, source))
                continue
            authorize_sources(context, page.business_metadata, historical=True)
            ordered.append((page, None))
        native_ids = {page.id for page, source in ordered if source is None}
        claims_by_page: dict[uuid.UUID, list[BrainClaim]] = defaultdict(list)
        if native_ids:
            for claim in _accepted_claims(context).using(alias).filter(page_id__in=native_ids):
                claims_by_page[claim.page_id].append(claim)
        claim_ids = [claim.id for claims in claims_by_page.values() for claim in claims]
        revision_by_claim: dict[uuid.UUID, BrainPageRevision] = {}
        if claim_ids:
            decisions = (
                BrainReviewDecision.objects.using(alias)
                .for_organization(context.organization_id)
                .filter(claim_id__in=claim_ids, outcome=BrainReviewDecision.Outcome.ACCEPTED)
                .select_related("revision")
            )
            revision_by_claim = {d.claim_id: d.revision for d in decisions}
        rows: list[dict[str, Any]] = []
        for page, source in ordered:
            if source is not None:
                rows.append({**_page_row(page, source), "claims": [_source_claim_row(source)]})
                continue
            rows.append(
                {
                    **_page_row(page),
                    "claims": [
                        _claim_row(claim, revision_by_claim.get(claim.id))
                        for claim in claims_by_page[page.id]
                    ],
                }
            )
        return rows


_SEARCH_STOPWORDS = frozenset(
    "a about all also am an and any are as at be been but by can could did do does for from get got had has have "
    "how i if in into is it its just like me more most my no not of on one or our out say says should so some than "
    "that the their them then there these they this to up us was we were what when where which who why will with "
    "would you your tell know sure much many".split()
)
_SEARCH_WORD = re.compile(r"[a-z0-9][a-z0-9'-]{2,}")


# Everyday sales words mapped to the words the Brain's own pages use.
_SEARCH_SYNONYMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ideal customer", ("icp", "segment")),
    ("icp", ("segment", "smb", "enterprise")),
    ("target customer", ("icp", "segment")),
    ("segment", ("smb", "mid-market", "enterprise")),
    ("market", ("tam", "segment")),
    ("door", ("unit", "smb")),
    ("proof", ("fact", "outcome")),
    ("small", ("smb",)),
    ("big", ("enterprise", "mid-market")),
    # How people ask about reply speed, versus how the Brain files it ("reply SLA").
    ("answer", ("reply", "sla", "hours")),
    ("respond", ("reply", "sla", "hours")),
    ("response", ("reply", "sla", "hours")),
    ("reply", ("sla", "hours", "response")),
    ("replies", ("reply", "sla", "hours")),
    ("how fast", ("reply", "sla", "hours")),
    ("how quick", ("reply", "sla", "hours")),
    ("turnaround", ("reply", "sla", "hours")),
    ("speed", ("reply", "sla", "hours")),
    ("inbound", ("reply", "sla")),
    ("sla", ("reply", "response", "hours")),
    # What the company is and who it sells to.
    ("company description", ("software", "sells", "company")),
    ("description", ("software", "sells")),
    ("what we do", ("software", "sells")),
    ("we do", ("software", "sells")),
    ("sell to", ("sells", "smb", "property")),
    ("sell", ("sells", "smb")),
)


def search_terms(query: str, *, limit: int = 6) -> list[str]:
    """The content words of a natural-language question, longest first, without stop words."""

    seen: dict[str, None] = {}
    for word in _SEARCH_WORD.findall(str(query or "").casefold()):
        word = word.strip("'-")
        if len(word) >= 3 and word not in _SEARCH_STOPWORDS:
            seen[word] = None
    return sorted(seen, key=lambda w: (-len(w), w))[:limit]


#: Roles a question can name. ``self``, ``other`` and ``unknown`` are not words a person asks by.
_ASKABLE_ROLES = tuple(r for r in ROLE_VOCABULARY if r not in {"self", "other", "unknown"})
_ROLE_TERM_TTL_SECONDS = 5.0
_role_term_cache: dict[tuple[str, str], tuple[float, tuple[str, ...]]] = {}


def clear_role_term_cache() -> None:
    """Forget the cached role words. A role decision calls this so the next question sees it."""

    _role_term_cache.clear()


def _page_aliases(page_facets: Any) -> list[str]:
    aliases = page_facets.get("aliases") if isinstance(page_facets, Mapping) else None
    if not isinstance(aliases, list):
        return []
    return [str(a).strip() for a in aliases if isinstance(a, str) and a.strip()]


def _tenant_role_terms(role: str) -> tuple[str, ...]:
    """Titles and aliases of the current organization's accepted pages holding ``role``.

    This is where the tenant's own names (its competitors, say) enter a search. They come
    from role data on the organization's pages, never from this module's source. The read
    is bounded, cached for seconds, and best effort: expansion must not break a search.
    """

    import time

    org_id = get_current_organization_id()
    if not org_id:
        return ()
    key = (str(org_id), role)
    cached = _role_term_cache.get(key)
    if cached and time.monotonic() - cached[0] < _ROLE_TERM_TTL_SECONDS:
        return cached[1]
    found: dict[str, None] = {}
    try:
        from tenancy.rls import bind_organization_session

        alias = current_tenant_db_alias()
        with transaction.atomic(using=alias):
            if not bind_organization_session(str(org_id), using=alias):
                return ()
            rows = (
                BrainPage.objects.using(alias)
                .for_organization(org_id)
                .filter(status=BrainPage.Status.ACCEPTED, roles__isnull=False)
                .values_list("title", "roles", "facets")[:500]
            )
            for title, roles, facets in rows:
                if role in accepted_roles(roles):
                    for name in [title, *_page_aliases(facets)]:
                        found[str(name).casefold()] = None
    except Exception:
        return ()
    terms = tuple(found)
    _role_term_cache[key] = (time.monotonic(), terms)
    return terms


def expand_search_terms(query: str, terms: list[str] | None = None) -> list[str]:
    """The question's content words plus the Brain's own words for the same idea.

    A question that names a role ("who are our competitors") also gets the titles and
    aliases of the organization's accepted pages that hold that role.
    """

    folded_query = str(query or "").casefold()
    expanded = list(terms if terms is not None else search_terms(query))
    for trigger, extras in _SEARCH_SYNONYMS:
        if trigger in folded_query or trigger in expanded:
            expanded = list(dict.fromkeys([*expanded, *extras]))
    for role in _ASKABLE_ROLES:
        if role in folded_query:
            expanded = list(dict.fromkeys([*expanded, *_tenant_role_terms(role)]))
    if re.search(r"\bwhat (?:does|do|is) (?:\w+ ){0,2}(?:do|about)\b|^(?:\w+ ){0,2}do$", folded_query.strip(" ?.!")):
        expanded = list(dict.fromkeys([*expanded, "software", "sells"]))
    return expanded


def _repair_typos(context: KnowledgeRequestContext, terms: list[str]) -> list[str]:
    """Add the closest accepted-page title word for a term that no page title holds."""

    import difflib

    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        titles = list(_accepted_pages(context).using(alias).values_list("title", flat=True)[:500])
    vocabulary = {w for t in titles for w in _SEARCH_WORD.findall(str(t).casefold())}
    repaired = list(terms)
    for term in terms:
        if term in vocabulary or len(term) < 4:
            continue
        close = difflib.get_close_matches(term, vocabulary, n=1, cutoff=0.8)
        if close:
            repaired.append(close[0])
    return list(dict.fromkeys(repaired))


def search_accepted(
    context: KnowledgeRequestContext, *, query: str, limit: int = 10, _expand: bool = True
) -> list[dict[str, Any]]:
    """Accepted pages (and their accepted claims) that best answer ``query``.

    A phrase a page holds verbatim is found first, in bounded batches, exactly as it always was;
    those hits are then ordered by how directly each page names the phrase (:func:`_phrase_rank`).
    When no page holds the phrase, the question is matched the way the library search box
    matches it: by the words a page uses, by their stems, by a close misspelling and by the
    library's own related words, ranked by how much of the question each page covers
    (:mod:`library_search`). Aria's read and the library search therefore find the same pages.
    ``_expand=False`` asks for the verbatim lookup alone.
    """

    _check_search_arguments(query, limit)
    found = _search_accepted_phrase(context, query=query, limit=limit)
    if not found and _expand:
        from .library_search import search_native_rows

        fallback = SearchRows(search_native_rows(context, query=query, limit=limit))
        fallback.scan_bounded = found.scan_bounded
        found = fallback
    if _expand and getattr(context, "purpose", "") in CORE_PACK_SEARCH_PURPOSES:
        found = _append_core_pack_matches(context, found, limit=limit)
    return found


def _append_core_pack_matches(
    context: KnowledgeRequestContext, rows: SearchRows, *, limit: int
) -> SearchRows:
    """Append always-on core pack pages to Aria's native search when enabled on the org."""
    from .brain_core_pack import (
        _dated_goal_metric,
        _one_per_type,
        cap_for_organization,
        measure_page,
    )
    from .models import TIER_0_TYPES

    alias = current_tenant_db_alias()
    seen_slugs = {str(r.get("slug") or "") for r in rows}
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        reader, organization = _visibility_scope(context)
        if (
            organization is None
            or (organization.settings or {}).get("brain_core_pack_in_drafts") is not True
        ):
            return rows
        decision = cap_for_organization(organization)
        candidates = list(
            _accepted_pages(context)
            .using(alias)
            .filter(
                always_on=True,
                page_type__in=TIER_0_TYPES,
                source_projection_id__isnull=True,
            )
            .order_by("slug")
        )
        visible = _visible_rows(
            [
                page
                for page in candidates
                if not (page.page_type == "goal-metric" and _dated_goal_metric(page))
            ],
            reader,
            organization,
        )
        served_pages, _ = _one_per_type(visible)
        total = 0
        for page in served_pages:
            size = measure_page(page)
            if total + size > decision.cap:
                continue
            total += size
            if page.slug not in seen_slugs:
                rows.append(_page_row(page))
                seen_slugs.add(page.slug)
    return rows


def _check_search_arguments(query: str, limit: int) -> None:
    needle = str(query or "").strip()
    if not needle:
        raise KnowledgeServiceError("query must contain a non-whitespace value")
    if len(needle) > MAX_QUERY_CHARS:
        raise KnowledgeServiceError(f"query exceeds the {MAX_QUERY_CHARS}-character limit")
    if not 1 <= limit <= MAX_SEARCH_RESULTS:
        raise KnowledgeServiceError(f"limit must be between 1 and {MAX_SEARCH_RESULTS}")


def _phrase_candidates(context: KnowledgeRequestContext, needle: str, *, using: str) -> Q | None:
    """Pages that can hold ``needle``: a superset of the phrase scan's matches, from indexes.

    Each arm is a lowercase ``LIKE`` on the exact expression a ``gin_trgm_ops`` index of
    migration 0030 covers (page title, page body, page aliases, claim text), so the database
    proposes the few pages that can match instead of the scan reading the whole Brain into
    Python. The scan still applies its own casefold test to every candidate, so this filter
    only removes pages that test would reject, with two stated exceptions:

    * a source-backed page is always a candidate, because the text it matches on (its
      source title and claim statement) is derived from the accepted revision, not stored;
    * a needle that is not plain ASCII returns ``None``: Python's ``casefold`` and Postgres'
      ``LOWER`` disagree on characters such as ``ß``, ``İ`` and final sigma, so the caller
      keeps the full, uncapped scan for it, exactly as before.

    What an ASCII needle can now miss, because ``LOWER`` folds less than ``casefold`` on the
    stored side: a page whose only match depends on a haystack ``ß`` or ligature (title
    ``Straße``, needle ``strasse``), or a claim whose only match depends on a dotless ``ı`` or
    long ``ſ``, which the old ``UPPER``-based claim test matched. Aliases are probed on their
    stored JSON text, where ``"`` and ``\\`` are escaped, so a needle holding either keeps every
    page that has aliases as a candidate.
    """

    if not needle.isascii():
        return None
    lowered = needle.lower()
    aliases_text = Lower(
        Coalesce(KeyTextTransform("aliases", "facets"), Value("", output_field=TextField()))
    )
    alias_arm = (
        Q(facets__has_key="aliases")
        if '"' in needle or "\\" in needle
        else Q(Contains(aliases_text, lowered))
    )
    claim_pages = (
        _accepted_claims(context)
        .using(using)
        .annotate(_lowered=Lower("text"))
        .filter(_lowered__contains=lowered)
        .values("page_id")
    )
    return (
        (Q(source_projection_id__isnull=False) & ~Q(slug__startswith="integration-outcome-"))
        | Q(Contains(Lower("title"), lowered))
        | Q(Contains(Lower("body"), lowered))
        | alias_arm
        | Q(id__in=Subquery(claim_pages))
    )


def _search_accepted_phrase(
    context: KnowledgeRequestContext, *, query: str, limit: int = 10
) -> SearchRows:
    """Accepted pages holding ``query`` verbatim, best answer first.

    The scan reads pages in ``(page_type, slug, id)`` order because that key is its batch
    cursor, and it still stops at ``limit`` matched pages. It reads only the candidates
    :func:`_phrase_candidates` proposes, and at most ``SEARCH_MAX_SCAN_BATCHES`` batches of
    them, so its cost follows the pages that can match, not the size of the Brain; that
    function states the two cases where this leg can now find fewer pages than a full scan.
    It does not answer in scan order: see :func:`_phrase_rank` for why the order matters
    and what it ranks by.
    """

    needle = str(query or "").strip()
    if not needle:
        raise KnowledgeServiceError("query must contain a non-whitespace value")
    if len(needle) > MAX_QUERY_CHARS:
        raise KnowledgeServiceError(f"query exceeds the {MAX_QUERY_CHARS}-character limit")
    if not 1 <= limit <= MAX_SEARCH_RESULTS:
        raise KnowledgeServiceError(f"limit must be between 1 and {MAX_SEARCH_RESULTS}")
    _validate_context(context, write=False)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        folded = needle.casefold()
        found = SearchRows()
        cursor: tuple[int, str, str, uuid.UUID] | None = None
        candidates = _phrase_candidates(context, needle, using=alias)
        pages = (
            _accepted_pages(context)
            .using(alias)
            .annotate(
                _is_source_backed=Case(
                    When(source_projection_id__isnull=False, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                )
            )
            .order_by("_is_source_backed", "page_type", "slug", "id")
        )
        if candidates is not None:
            pages = pages.filter(candidates)
        # Invariant for the transaction: one reader and organization serve every batch.
        reader, organization = _visibility_scope(context)
        batches = 0
        while len(found) < limit:
            if candidates is not None and batches == SEARCH_MAX_SCAN_BATCHES:
                # Stated, never silent: matches past the cap are not read. Only a candidate
                # left unread makes the scan bounded; candidates that exactly fill the cap
                # were all read.
                remaining = pages
                if cursor is not None:
                    is_src, page_type, slug, page_id = cursor
                    remaining = remaining.filter(
                        Q(_is_source_backed__gt=is_src)
                        | Q(_is_source_backed=is_src, page_type__gt=page_type)
                        | Q(_is_source_backed=is_src, page_type=page_type, slug__gt=slug)
                        | Q(
                            _is_source_backed=is_src,
                            page_type=page_type,
                            slug=slug,
                            id__gt=page_id,
                        )
                    )
                if not remaining.exclude(
                    source_projection_id__isnull=False,
                    slug__startswith="integration-outcome-",
                ).exists():
                    break
                found.scan_bounded = True
                logger.warning(
                    "Brain phrase scan stopped at its batch cap",
                    extra={
                        "request_id": str(getattr(context, "request_id", "") or ""),
                        "batches": batches,
                        "batch_rows": SEARCH_SCAN_BATCH,
                        "found": len(found),
                        "limit": limit,
                    },
                )
                break
            batches += 1
            batch = pages
            if cursor is not None:
                is_src, page_type, slug, page_id = cursor
                batch = batch.filter(
                    Q(_is_source_backed__gt=is_src)
                    | Q(_is_source_backed=is_src, page_type__gt=page_type)
                    | Q(_is_source_backed=is_src, page_type=page_type, slug__gt=slug)
                    | Q(
                        _is_source_backed=is_src,
                        page_type=page_type,
                        slug=slug,
                        id__gt=page_id,
                    )
                )
            batch_rows = list(batch[:SEARCH_SCAN_BATCH])
            if not batch_rows:
                break
            # The cursor advances over the UNFILTERED batch: a batch of pages this
            # reader may not see is skipped, never treated as the end of the scan,
            # or a visibility level would silently hide every later page too.
            last = batch_rows[-1]
            cursor = (
                int(getattr(last, "_is_source_backed", 1 if last.source_projection_id else 0)),
                last.page_type,
                last.slug,
                last.id,
            )
            page_rows = _visible_rows(batch_rows, reader, organization)
            if not page_rows:
                continue
            source_ids, source_views = _source_views(
                context, page_rows, using=alias, now=timezone.now()
            )
            native_claim_page_ids = set(
                _accepted_claims(context)
                .using(alias)
                .filter(page_id__in=[page.id for page in page_rows], text__icontains=needle)
                .exclude(page_id__in=source_ids)
                .values_list("page_id", flat=True)
            )
            for page in page_rows:
                source = source_views.get(page.id)
                if page.id in source_ids:
                    if source is None or not (
                        folded in source.title.casefold() or folded in source.claim.text.casefold()
                    ):
                        continue
                elif not (
                    folded in page.title.casefold()
                    or folded in page.body.casefold()
                    or page.id in native_claim_page_ids
                    or any(folded in alias.casefold() for alias in _page_aliases(page.facets))
                ):
                    continue
                if source is None and not _native_page_available(context, page):
                    continue
                found.append(_page_row(page, source))
                if len(found) >= limit and page.id in source_ids:
                    break
            found.sort(key=lambda row: _phrase_rank(row, folded))
            if len(found) > limit:
                del found[limit:]
        found.sort(key=lambda row: _phrase_rank(row, folded))
        return found


#: The label a reader sees for each page type, folded for matching. It is the one
#: declaration in ``models.BRAIN_PAGE_TYPES``: a local copy drifted once and made an ``icp``
#: page read as "Icp" in the library while the Brain calls it "ICP".
_PAGE_TYPE_LABELS = {key: label.casefold() for key, label in BRAIN_PAGE_TYPES}


def _phrase_rank(row: Mapping[str, Any], needle: str) -> tuple[int, str, str]:
    """How well one phrase hit answers a question: four tiers, then the page's own name.

    The scan's page order is a cursor key, not a relevance order, so returning hits in it
    made the page type's alphabetical position the answer for any short question -- every
    page that says the word matches, and there is no ranking above the page order. Measured
    on the parent commit: ``"ICP"`` returned a ``competitor`` page that only mentions ICP in
    its body before the page titled "ICP", and ``"owner portal"`` returned the page *titled*
    "Owner portal" last, behind two pages that only mention it and one longer title that
    holds it. On the 235-page client bundle BR-5 measured ``icp`` and ``sfr`` at rank 9 on
    Aria's read where the library box ranks them 1; on the current 211-page bundle, before this
    change, ``icp`` was rank 9 of 10 and ``sfr`` was not returned at all.

    The tiers are the cheapest evidence first: the title is the question (0), the title
    holds it (1), the page is filed under that name by its slug or page type (2), or only a
    body, claim or alias mentions it (3). Ties fall to the title and then the slug, so two
    runs answer identically. This orders the hits the scan already found; it changes neither
    which pages match nor how many the scan collects.
    """

    title = str(row.get("title") or "").strip().casefold()
    slug = str(row.get("slug") or "")
    filed_under = _directory_key(slug)
    label = _PAGE_TYPE_LABELS.get(str(row.get("page_type") or ""), "")
    if title == needle:
        tier = 0
    elif needle in title:
        tier = 1
    elif needle in filed_under or needle in label:
        tier = 2
    else:
        tier = 3
    return (tier, title, slug)


def accepted_subject_names(context: KnowledgeRequestContext, *, limit: int = 500) -> tuple[str, ...]:
    """Titles and aliases of the accepted pages this actor may read: the names a question can use.

    Routing uses these to tell that "How is one vendor different from another?" is a Brain
    question and to repair "buildum". It reads exactly the pages ``list_accepted_pages`` would
    return to this actor, so a name the actor cannot see never shapes a question.
    """

    _validate_context(context, write=False)
    alias = current_tenant_db_alias()
    names: dict[str, None] = {}
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        reader, organization = _visibility_scope(context)
        pages = _visible_rows(
            list(
                _accepted_pages(context)
                .using(alias)
                .order_by("page_type", "slug", "id")[:limit]
            ),
            reader,
            organization,
        )
        source_ids, source_views = _source_views(context, pages, using=alias, now=timezone.now())
        for page in pages:
            if page.id in source_ids:
                source = source_views.get(page.id)
                if source is not None:
                    names[source.title] = None
                continue
            for name in (page.title, *_page_aliases(page.facets)):
                if str(name).strip():
                    names[str(name).strip()] = None
    return tuple(names)


def _directory_key(value: str) -> str:
    """A name as a question or a subject ref spells it: case, hyphens and underscores do not matter."""

    return " ".join(re.sub(r"[-_/]+", " ", str(value or "").casefold()).split())


def accepted_page_directory(
    context: KnowledgeRequestContext, *, limit: int = 500
) -> dict[str, tuple[str, str, str]]:
    """Folded slug, title and alias -> (title, as_of, owner) for the accepted pages this actor may read.

    A governed claim names its subject by slug ("acme-co", "pricing-model"). The name a reader
    knows the page by, and who owns it and when it was recorded, live on the page; this is the
    one read that lets an answer cite the claim under its page's name with its provenance.
    """

    _validate_context(context, write=False)
    alias = current_tenant_db_alias()
    directory: dict[str, tuple[str, str, str]] = {}
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        reader, organization = _visibility_scope(context)
        pages = _visible_rows(
            list(
                _accepted_pages(context)
                .using(alias)
                .order_by("page_type", "slug", "id")[:limit]
            ),
            reader,
            organization,
        )
        source_ids, source_views = _source_views(context, pages, using=alias, now=timezone.now())
        for page in pages:
            source = source_views.get(page.id)
            if page.id in source_ids and source is None:
                continue
            row = _page_row(page, source)
            entry = (str(row["title"]), str(row["as_of"]), _owner_label(page))
            for name in (page.slug, row["title"], *(_page_aliases(page.facets) if source is None else ())):
                key = _directory_key(str(name))
                if key:
                    directory.setdefault(key, entry)
    return directory


def list_pages_with_role(context: KnowledgeRequestContext, *, role: str) -> list[dict[str, Any]]:
    """Accepted pages whose accepted, current roles include ``role``.

    This is the read behind "who are our competitors". A proposed role and ``unknown`` never
    match, so a guess that no person confirmed cannot reach an answer.
    """

    if role not in ROLE_VOCABULARY and not is_tenant_term(str(role)):
        raise KnowledgeServiceError(f"unknown role {role!r}")
    _validate_context(context, write=False)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        reader, organization = _visibility_scope(context)
        pages = _visible_rows(
            [
                page
                for page in _accepted_pages(context).using(alias).filter(roles__isnull=False)
                if role in accepted_roles(page.roles)
            ],
            reader,
            organization,
        )
        source_ids, source_views = _source_views(context, pages, using=alias, now=timezone.now())
        return [
            _page_row(page, source_views.get(page.id))
            for page in pages
            if page.id not in source_ids
        ]


AcceptedProposalKind = Literal["page", "claim", "edit"]


class AcceptedProposal(TypedDict):
    kind: AcceptedProposalKind
    proposal_id: str


def accepted_page_history(context: KnowledgeRequestContext, *, slug: str) -> list[dict[str, Any]]:
    """The revisions of an accepted page, NEWEST first (highest version first)."""

    _validate_context(context, write=False)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        page, source = _visible_page(context, slug=slug, using=alias, now=timezone.now())
        if source is not None:
            raise KnowledgeAuthorizationError("Source-backed Brain history is unavailable.")
        revisions = list(
            BrainPageRevision.objects.for_organization(context.organization_id)
            .filter(page=page)
            .order_by("-version")
        )
        revision_ids = [revision.id for revision in revisions]
        proposals: dict[uuid.UUID, set[tuple[AcceptedProposalKind, str]]] = defaultdict(set)
        decisions = (
            BrainReviewDecision.objects.using(alias)
            .for_organization(context.organization_id)
            .filter(
                page_id=page.id,
                revision_id__in=revision_ids,
                outcome=BrainReviewDecision.Outcome.ACCEPTED,
            )
            .filter(
                Q(claim__isnull=True)
                | Q(claim__organization_id=context.organization_id, claim__page_id=page.id)
            )
            .values_list("revision_id", "page_id", "claim_id")
        )
        for revision_id, page_id, claim_id in decisions:
            if claim_id:
                proposals[revision_id].add(("claim", str(claim_id)))
            else:
                proposals[revision_id].add(("page", str(page_id)))
        edits = (
            BrainPageEdit.objects.using(alias)
            .for_organization(context.organization_id)
            .filter(
                page_id=page.id, revision_id__in=revision_ids, status=BrainPageEdit.Status.ACCEPTED
            )
            .values_list("revision_id", "id")
        )
        for revision_id, edit_id in edits:
            proposals[revision_id].add(("edit", str(edit_id)))
        accepted_proposals: dict[uuid.UUID, list[AcceptedProposal]] = {
            revision_id: [
                {"kind": kind, "proposal_id": proposal_id}
                for kind, proposal_id in sorted(identities)
            ]
            for revision_id, identities in proposals.items()
        }
        from .business_pages import authorize_sources
        for revision in revisions:
            authorize_sources(context, revision.business_metadata, historical=True)
        return [
            {
                "revision_id": str(revision.id),
                "reason": revision.reason,
                "version": revision.version,
                "page_type": revision.page_type,
                "as_of": revision.as_of.isoformat(),
                "accepted_proposals": accepted_proposals.get(revision.id, []),
                "title": revision.title,
                "body": revision.body,
                "business_metadata": revision.business_metadata,
                "source_state": revision.source_state,
                "claims": revision.claims,
                "accepted_by": revision.accepted_by,
                "accepted_at": revision.created_at.isoformat(),
            }
            for revision in revisions
        ]


def revision_diff(
    context: KnowledgeRequestContext, *, slug: str, from_version: int, to_version: int
) -> dict[str, Any]:
    """What changed between two revisions of an accepted page.

    ``body_diff`` is a unified line diff; ``claims_added`` / ``claims_removed`` are
    the frozen claim rows present in only one side, matched by claim id.
    """

    _validate_context(context, write=False)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        page, source = _visible_page(context, slug=slug, using=alias, now=timezone.now())
        if source is not None:
            raise KnowledgeAuthorizationError("Source-backed Brain history is unavailable.")
        found = {
            r.version: r
            for r in BrainPageRevision.objects.for_organization(context.organization_id).filter(
                page=page, version__in=[from_version, to_version]
            )
        }
        for version in (from_version, to_version):
            if version not in found:
                raise KnowledgeNotFound(f"no revision {version}")
        old, new = found[from_version], found[to_version]
        old_ids = {c["id"] for c in old.claims}
        new_ids = {c["id"] for c in new.claims}
        return {
            "from_version": from_version,
            "to_version": to_version,
            "title_changed": old.title != new.title,
            "from_title": old.title,
            "to_title": new.title,
            "body_diff": "\n".join(
                difflib.unified_diff(
                    old.body.splitlines(),
                    new.body.splitlines(),
                    fromfile=f"v{from_version}",
                    tofile=f"v{to_version}",
                    lineterm="",
                )
            ),
            "claims_added": [c for c in new.claims if c["id"] not in old_ids],
            "claims_removed": [c for c in old.claims if c["id"] not in new_ids],
        }


def picked_page_claims(organization: Any, slugs: Iterable[str]) -> list[dict[str, Any]]:
    """Grounding claims for Brain pages an operator picked by slug.

    The operator named these pages as the grounding for one brief, so the read is by slug and
    not by relevance. It keeps the caller out of the module's models.
    """

    wanted = [slug for slug in slugs if slug]
    if not wanted:
        return []
    # A system read has no actor, so it can resolve no team, visibility role or
    # private author: only ``org`` pages may ground a brief. The read also serves
    # accepted rows only, because a proposed page is not knowledge yet.
    from .brain_visibility import ReaderIdentity, page_is_visible

    rows = BrainPage.all_objects.filter(
        organization=organization,
        slug__in=wanted,
        status=BrainPage.Status.ACCEPTED,
    )
    return [
        {
            "claim_id": f"brain:{page.slug}",
            "text": f"{page.title}: {str(page.body or '')[:1400]}",
            "authority": "accepted",
            "freshness": "",
            "epistemic_class": "company_knowledge",
            "evidence_ids": [],
        }
        for page in rows
        if page_is_visible(page, ReaderIdentity(), organization=organization)[0]
    ]


__all__ = [
    "CORE_PACK_SEARCH_PURPOSES",
    "clear_role_term_cache",
    "list_pages_with_role",
    "picked_page_claims",
    "revision_diff",
    "accepted_page_history",
    "list_accepted_pages",
    "read_accepted_page",
    "read_accepted_page_by_id",
    "search_accepted",
]
