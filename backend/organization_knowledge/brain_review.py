"""The Company Brain review queue: agents propose, a person accepts or dismisses.

A proposal is a page or a claim with status ``proposed``. Nothing an agent writes
here can be accepted: :func:`propose_page` and :func:`propose_claim` always write
``proposed`` rows, and :func:`accept` / :func:`dismiss` refuse any actor that is
not a person (``system:``, ``aria:`` and ``agent:`` actors are not) and any
person whose ``reviewer_role`` (supplied by the HTTP view) is not an org admin. Acceptance
flips the status and writes one :class:`BrainPageRevision` plus one
:class:`BrainReviewDecision` per accepted row, in one transaction.

Revisions are the page's history. :func:`propose_page_edit` queues a
:class:`BrainPageEdit` against an accepted page; it changes nothing until a person
calls ``accept(edit_id=...)``, which writes the next revision carrying the edit's
reason. :func:`restore_revision` (person only) writes a NEW revision that copies an
older revision's text; history is never rewritten. Dismissal
keeps the proposed row, writes a decision, and removes it from the queue.

Reads that feed an answer or generated copy do not live here; they live in
:mod:`brain_reads`, which returns accepted rows only. This module is the only
reader of unaccepted rows.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal, NotRequired, Sequence, TypedDict
from uuid import UUID

from django.db import transaction
from django.db.models import Case, Count, IntegerField, Q, Value, When
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from tenancy.connection_manager import current_tenant_db_alias
from users.access_roles import TENANT_ADMIN_ROLES, normalize_platform_role

from . import brain_hold, brain_reads
from .brain_category import CATEGORY_CRITERIA
from .brain_proposal_preview import (
    PREVIEW_CONFLICT,
    PREVIEW_REQUIRED,
    AcceptResult,
    BrainProposalPreview,
    BrainReviewConflict,
    LockedProposal,
    PageSnapshot,
    _build_preview,
    _claim_snapshot,
    _page_snapshot,
)
from .brain_core_pack import assert_accept_within_cap
from .brain_visibility import page_target, target_resolves
from .business_pages import PAGE_CATALOG, PAGE_GROUPS_ON_WIRE, BusinessMetadataPayload, page_group
from .models import (
    BrainClaim,
    BrainPage,
    BrainPageEdit,
    BrainPageRevision,
    BrainReviewDecision,
)
from .services import (
    KnowledgeAuthorizationError,
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _validate_context,
)

NON_PERSON_ACTOR_PREFIXES = ("system:", "aria:", "agent:")
MAX_QUEUE_ROWS = 200


from .brain_edit_content import SourceState, source_state, source_reason, apply_source_state


def _assert_visibility_resolves(context: KnowledgeRequestContext, page: BrainPage) -> None:
    """Refuse acceptance of a page whose visibility level or target does not resolve.

    The order is fixed by D50 clause 4: the vocabulary lands, existing rows are
    backfilled, and only then does an unknown level refuse at accept. Refusing
    first would silently remove a page the product already serves.
    """

    from users.models import Organization

    organization = Organization.objects.filter(id=context.organization_id).first()
    if organization is None:
        raise KnowledgeAuthorizationError("organization does not resolve")
    target = page_target(page)
    resolves, reason = target_resolves(organization, target)
    if not resolves:
        raise KnowledgeServiceError(
            f"page visibility {target.level!r} {reason}: a page whose target does not "
            "resolve cannot be accepted"
        )

#: The groups a pending page can be filed under, in the order the queue lists them.
#: The six are the catalog's own groups, so the queue cannot invent a seventh business
#: group; ``other`` is every page type the catalog does not file. A page's queue group
#: comes from its ``page_type`` only: a legacy stored ``page_group`` is not read here.
QUEUE_GROUPS: tuple[str, ...] = (*PAGE_GROUPS_ON_WIRE, "other")
QUEUE_OTHER_GROUP = "other"
#: A search box is bounded; a longer pattern is refused rather than run.
MAX_QUEUE_QUERY_CHARS = 200
#: A page type is at most 20 characters in storage; the wire bound leaves room.
MAX_QUEUE_PAGE_TYPE_CHARS = 60
_QUEUE_GROUP_RANK: dict[str, int] = {group: rank for rank, group in enumerate(QUEUE_GROUPS)}
_PAGE_TYPE_GROUPS: dict[str, str] = {
    page_type: page_group(page_type) or QUEUE_OTHER_GROUP for page_type in PAGE_CATALOG
}


class BrainReviewQueue(TypedDict):
    """The queue a person reviews: bounded rows, the true count and the group facets.

    ``facets`` means waiting PAGES per group, not the per-page ``facets`` field the
    bundle writes; the contract doc states the difference.
    """

    pages: list[dict[str, Any]]
    claims: list[dict[str, Any]]
    edits: list[dict[str, Any]]
    total: int
    truncated: bool
    facets: dict[str, int]
    #: Held counts for the rows this read returned; absent when ``with_holds`` is false.
    holds: NotRequired[dict[str, Any]]


def _require_person(context: KnowledgeRequestContext) -> None:
    actor = context.actor_id.lower()
    if actor.startswith(NON_PERSON_ACTOR_PREFIXES):
        raise KnowledgeAuthorizationError(
            "only a person can accept or dismiss a proposal; agents can only propose"
        )


def _require_reviewer_role(reviewer_role: str | None) -> None:
    """Fail closed unless the caller's resolved org role is an administrator.

    Mirrors ``users.permissions.IsOrganizationAdmin`` (``TENANT_ADMIN_ROLES``).
    The HTTP view resolves the role and passes it in; an absent role is refused.
    """

    if normalize_platform_role(reviewer_role) not in TENANT_ADMIN_ROLES:
        raise KnowledgeAuthorizationError(
            "an organization administrator role is required to review Brain proposals"
        )


_DELEGATABLE_MEMBER_ROLES = frozenset({"user", "member"})


def _require_reviewer(context: KnowledgeRequestContext, reviewer_role: str | None) -> None:
    _require_person(context)
    _require_reviewer_role(reviewer_role)


def _require_reviewer_entry(context: KnowledgeRequestContext, reviewer_role: str | None) -> None:
    """Fast pre-transaction check: must be a person with either an admin role or a delegatable member role."""
    _require_person(context)
    normalized = normalize_platform_role(reviewer_role)
    if normalized not in TENANT_ADMIN_ROLES and normalized not in _DELEGATABLE_MEMBER_ROLES:
        raise KnowledgeAuthorizationError(
            "an organization administrator role is required to review Brain proposals"
        )


def _require_reviewer_for_page(
    context: KnowledgeRequestContext,
    reviewer_role: str | None,
    page: BrainPage,
) -> None:
    """Verify the caller is either an org admin or an identity-bound domain owner for ``page``."""
    _require_person(context)
    normalized = normalize_platform_role(reviewer_role)
    if normalized in TENANT_ADMIN_ROLES:
        return
    if normalized in _DELEGATABLE_MEMBER_ROLES:
        from .brain_owners import is_domain_reviewer

        if is_domain_reviewer(context.organization_id, context.actor_id, page=page):
            return
    raise KnowledgeAuthorizationError(
        "an organization administrator role is required to review Brain proposals"
    )



def _claim_input(claim: dict[str, Any]) -> dict[str, Any]:
    missing = [key for key in ("text", "source_ref", "observed_at") if not claim.get(key)]
    if missing:
        raise KnowledgeServiceError(f"claim is missing {', '.join(missing)}")
    return claim


def _require_native_page(
    context: KnowledgeRequestContext,
    page: BrainPage,
    *,
    using: str,
    not_found_message: str = "no such proposal",
) -> None:
    source_ids, source_views = brain_reads._source_views(
        context,
        [page],
        using=using,
        now=timezone.now(),
    )
    if page.id not in source_ids:
        return
    if page.id not in source_views:
        raise KnowledgeNotFound(not_found_message)
    raise KnowledgeAuthorizationError("source-backed Brain pages are read-only")


def propose_page(
    context: KnowledgeRequestContext,
    *,
    page_type: str,
    title: str,
    slug: str,
    body: str,
    as_of: datetime,
    author_kind: str = BrainPage.AuthorKind.AGENT,
    author_ref: str = "",
    folder: str = "",
    category: str = "",
    claims: Sequence[dict[str, Any]] = (),
    business_metadata: BusinessMetadataPayload | None = None,
    catalog_proposal: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a proposed page (and proposed claims). Never creates accepted knowledge."""

    _validate_context(context, write=True)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        from .business_pages import authorize_catalog_proposal, authorize_sources
        metadata = authorize_sources(context, business_metadata, historical=False)
        catalog_spec = authorize_catalog_proposal(context, catalog_proposal, historical=False)
        if BrainPage.objects.for_organization(context.organization_id).filter(slug=slug).exists():
            raise BrainReviewConflict("a page with that slug already exists")
        if category and category not in CATEGORY_CRITERIA:
            raise KnowledgeServiceError("unknown knowledge category")
        facets = {"knowledge_category": category} if category else None
        extra_columns = catalog_spec.live_page_fields(facets) if catalog_spec is not None else {"facets": facets}
        resolved_page_type = str(extra_columns.pop("page_type", page_type))
        page = BrainPage.objects.create(
            organization_id=context.organization_id,
            page_type=resolved_page_type,
            title=title,
            slug=slug,
            body=body,
            business_metadata=metadata.model_dump(mode="json") if metadata else None,
            status=BrainPage.Status.PROPOSED,
            as_of=as_of,
            author_kind=author_kind,
            author_ref=author_ref or context.actor_id,
            folder=folder,
            **extra_columns,
        )
        for claim in claims:
            claim = _claim_input(dict(claim))
            BrainClaim.objects.create(
                organization_id=context.organization_id,
                page=page,
                text=claim["text"],
                source_ref=claim["source_ref"],
                observed_at=claim["observed_at"],
                confidence=claim.get("confidence", ""),
                status=BrainClaim.Status.PROPOSED,
            )
        return {"page_id": str(page.id), "slug": page.slug, "status": page.status}


def propose_claim(
    context: KnowledgeRequestContext,
    *,
    slug: str,
    text: str,
    source_ref: str,
    observed_at: datetime,
    confidence: str = "",
) -> dict[str, Any]:
    """Propose one claim on an existing page; it stays out of reads until accepted."""

    _validate_context(context, write=True)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        page = (
            BrainPage.objects.for_organization(context.organization_id)
            .select_for_update(no_key=True)
            .filter(slug=slug)
            .first()
        )
        if page is None:
            raise KnowledgeNotFound("no page with that slug")
        _require_native_page(
            context,
            page,
            using=alias,
            not_found_message="no page with that slug",
        )
        claim = BrainClaim.objects.create(
            organization_id=context.organization_id,
            page=page,
            text=text,
            source_ref=source_ref,
            observed_at=observed_at,
            confidence=confidence,
            status=BrainClaim.Status.PROPOSED,
        )
        return {"claim_id": str(claim.id), "page_id": str(page.id), "status": claim.status}


def _queue_wanted(query: str, group: str, page_type: str) -> tuple[str, str, str]:
    """Validate the three queue filters. An unknown value is refused, never an empty queue."""

    text = str(query or "").strip()
    if len(text) > MAX_QUEUE_QUERY_CHARS:
        raise KnowledgeServiceError(f"q must be {MAX_QUEUE_QUERY_CHARS} characters or fewer")
    wanted_group = str(group or "").strip()
    if wanted_group and wanted_group not in QUEUE_GROUPS:
        raise KnowledgeServiceError(f"group must be one of {', '.join(QUEUE_GROUPS)}")
    wanted_type = str(page_type or "").strip()
    if len(wanted_type) > MAX_QUEUE_PAGE_TYPE_CHARS:
        raise KnowledgeServiceError(
            f"page_type must be {MAX_QUEUE_PAGE_TYPE_CHARS} characters or fewer"
        )
    return text, wanted_group, wanted_type


def _queue_group_q(group: str, *, prefix: str = "") -> Q:
    """The filter for one catalog group on a page or a related page's ``page_type``."""

    field = f"{prefix}page_type"
    if group == QUEUE_OTHER_GROUP:
        return ~Q(**{f"{field}__in": PAGE_CATALOG})
    return Q(
        **{
            f"{field}__in": [
                page_type
                for page_type, group_key in _PAGE_TYPE_GROUPS.items()
                if group_key == group
            ]
        }
    )


def _filter_queue_pages(pages, *, query: str, group: str, page_type: str):
    if query:
        pages = pages.filter(Q(title__icontains=query) | Q(slug__icontains=query))
    if group:
        pages = pages.filter(_queue_group_q(group))
    if page_type:
        pages = pages.filter(page_type=page_type)
    return pages


def _filter_queue_claims(claims, *, query: str, group: str, page_type: str):
    if query:
        claims = claims.filter(
            Q(text__icontains=query)
            | Q(page__slug__icontains=query)
            | Q(page__title__icontains=query)
        )
    if group:
        claims = claims.filter(_queue_group_q(group, prefix="page__"))
    if page_type:
        claims = claims.filter(page__page_type=page_type)
    return claims


def _filter_queue_edits(edits, *, query: str, group: str, page_type: str):
    if query:
        edits = edits.filter(
            Q(title__icontains=query)
            | Q(reason__icontains=query)
            | Q(page__slug__icontains=query)
            | Q(page__title__icontains=query)
        )
    if group:
        edits = edits.filter(_queue_group_q(group, prefix="page__"))
    if page_type:
        edits = edits.filter(page__page_type=page_type)
    return edits


def _queue_group_rank() -> Case:
    """The list order of a page's catalog group; an unfiled type sorts last."""

    return Case(
        *[
            When(page_type=page_type, then=Value(_QUEUE_GROUP_RANK[group]))
            for page_type, group in _PAGE_TYPE_GROUPS.items()
        ],
        default=Value(_QUEUE_GROUP_RANK[QUEUE_OTHER_GROUP]),
        output_field=IntegerField(),
    )


def _queue_facets(pending_pages) -> dict[str, int]:
    """Pending PAGE counts per group; unfiltered, so the chips stay stable."""

    facets = {group: 0 for group in QUEUE_GROUPS}
    for page_type, rows in (
        pending_pages.order_by().values_list("page_type").annotate(rows=Count("id"))
    ):
        facets[_PAGE_TYPE_GROUPS.get(page_type, QUEUE_OTHER_GROUP)] += rows
    return facets


def _proposal_page_ids(context: KnowledgeRequestContext) -> set[UUID]:
    """The only pages a pending review row can belong to.

    ``brain_reads._source_backed_page_ids`` decides a page from that page alone: its
    own ``source_projection_id``, its claims' lineage, and the claims its revision
    snapshots reference. So classifying these candidates and intersecting the result
    with them is the same set as classifying the whole organization's Brain -- and it
    reads the proposal set instead of the library. Classifying the whole Brain made an
    empty queue take 5.4 s across 5,000 pages in staging before extraction into binah
    (2026-11-07). It read every page id, revision snapshot and referenced claim, then
    inlined a 5,000-element ``exclude`` into each queue statement.
    """

    organization_id = context.organization_id
    page_ids: set[UUID] = set(
        BrainPage.objects.for_organization(organization_id)
        .filter(status=BrainPage.Status.PROPOSED, review_decisions__isnull=True)
        .values_list("id", flat=True)
    )
    page_ids.update(
        BrainClaim.objects.for_organization(organization_id)
        .filter(
            status=BrainClaim.Status.PROPOSED,
            page__status=BrainPage.Status.ACCEPTED,
            review_decisions__isnull=True,
        )
        .values_list("page_id", flat=True)
    )
    page_ids.update(_pending_edit_page_ids(context))
    return page_ids


def _source_page_ids_among(
    context: KnowledgeRequestContext, *, using: str, page_ids: set[UUID]
) -> set[UUID]:
    """Source-backed pages among ``page_ids``; no candidates cost no query."""

    if not page_ids:
        return set()
    return brain_reads._source_backed_page_ids(context, using=using, page_ids=page_ids)


def _pending_edit_page_ids(context: KnowledgeRequestContext) -> set[UUID]:
    """The pages a still-proposed edit belongs to; the edit's own page set."""

    return set(
        BrainPageEdit.objects.for_organization(context.organization_id)
        .filter(status=BrainPageEdit.Status.PROPOSED)
        .values_list("page_id", flat=True)
    )


def _pending_edit_queryset(
    context: KnowledgeRequestContext,
    *,
    using: str,
    source_page_ids: set[UUID],
):
    """Proposed edits a person may still decide; ``BrainPageEdit.Meta`` orders them."""

    return (
        BrainPageEdit.objects.for_organization(context.organization_id)
        .filter(status=BrainPageEdit.Status.PROPOSED)
        .exclude(page_id__in=source_page_ids)
    )


#: A queue row says what a page is about in one line; the card carries the whole body.
SUMMARY_MAX_CHARS = 160
#: Only the first characters of a body can reach a 160-character line: stripping markdown
#: only ever shortens the text, so the head of the body decides the summary and a pasted
#: 100 KB document cannot make the queue read it. The scan bound keeps the queue's cost the
#: proposal set even when one proposal carries a whole document.
BODY_SUMMARY_SCAN_CHARS = 2_000

_INTERNAL_LINK_LABELLED = re.compile(r"\[\[[^\[\]|]*\|([^\[\]]*)\]\]")
_INTERNAL_LINK = re.compile(r"\[\[([^\[\]]+)\]\]")
_CODE_SPAN = re.compile(r"`([^`]*)`")
_BOLD = re.compile(r"\*\*([^*]+)\*\*")
_EMPHASIS = re.compile(r"(?:^|(?<=[\s(]))\*([^*\n]+)\*(?=\s|$|[.,;:!?)])")
_HEADING = re.compile(r"^[ \t]*#{1,6}[ \t]+", re.MULTILINE)
_BULLET = re.compile(r"^[ \t]*[-*+][ \t]+", re.MULTILINE)
_NUMBERED = re.compile(r"^[ \t]*\d+[.)][ \t]+", re.MULTILINE)
_QUOTE = re.compile(r"^[ \t]*>[ \t]?", re.MULTILINE)
#: Marks a stored body can carry without a pair (an unfinished draft, a truncated paste, a
#: span that crosses the scan bound below). They are never prose, so a row never shows them
#: even when the strip above found no pair to remove.
_MARK_RESIDUE = re.compile(r"\[\[|\]\]|\*+|`")
_WHITESPACE = re.compile(r"\s+")
#: A sentence ends where a terminal mark ends a word -- at a space or at the end. A dot inside
#: a decimal ("~1.5") or a file name ("bundle.yaml") is not a sentence end, so the search
#: walks forward to the first mark that is: a row that read "Value: ~1." was the bare row this
#: helper exists to remove, and one that ran past the first sentence broke its own promise.
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")


def page_row_summary(body: str) -> str:
    """One plain-text line about a page, from its stored body and nothing else.

    A person scanning 200 proposals learns what each page says without opening it. The
    marks the Brain's own bodies use are stripped to their visible text (``**bold**``,
    ``*emphasis*``, ``#`` headings, list and quote markers, inline code, and
    ``[[Target]]`` / ``[[Target|label]]`` to the target or the label), whitespace is
    collapsed, and the first sentence is taken -- or, when it is longer than
    ``SUMMARY_MAX_CHARS``, the longest word-boundary prefix that fits, marked ``…``.
    An empty body is ``""``: the row then says nothing rather than inventing a line.
    """

    if not body:
        return ""
    text = body[:BODY_SUMMARY_SCAN_CHARS].replace("\r\n", "\n").replace("\r", "\n")
    text = _INTERNAL_LINK_LABELLED.sub(r"\1", text)
    text = _INTERNAL_LINK.sub(r"\1", text)
    text = _CODE_SPAN.sub(r"\1", text)
    text = _BOLD.sub(r"\1", text)
    text = _HEADING.sub("", text)
    text = _BULLET.sub("", text)
    text = _NUMBERED.sub("", text)
    text = _QUOTE.sub("", text)
    text = _EMPHASIS.sub(r"\1", text)
    text = _MARK_RESIDUE.sub("", text)
    plain = _WHITESPACE.sub(" ", text).strip()
    if not plain:
        return ""
    end = _SENTENCE_END.search(plain)
    line = plain[: end.end()].strip() if end else plain
    if len(line) <= SUMMARY_MAX_CHARS:
        return line
    head = line[:SUMMARY_MAX_CHARS]
    boundary = head.rfind(" ")
    return f"{(head[:boundary] if boundary > SUMMARY_MAX_CHARS // 2 else head).rstrip()}…"


def _edit_payload(edit: BrainPageEdit) -> dict[str, Any]:
    return {
        "edit_id": str(edit.id),
        "page_id": str(edit.page_id),
        "page_slug": edit.page.slug,
        "title": edit.title,
        "reason": edit.reason,
        "proposed_by": edit.proposed_by,
        "base_version": edit.base_version,
    }


def _hold_counts(
    context: KnowledgeRequestContext,
    *,
    using: str,
    pages: Sequence[BrainPage],
    claims: Sequence[BrainClaim],
    edits: Sequence[BrainPageEdit],
    page_rows: list[dict[str, Any]],
    claim_rows: list[dict[str, Any]],
    edit_rows: list[dict[str, Any]],
    truncated: bool,
) -> dict[str, Any]:
    """Attach each row's hold verdict and count the held rows of this read.

    One verdict per row, so ``counts`` sum to ``total``: a row held for more than one
    reason reports the first mode in ``brain_hold.HOLD_MODES`` order. The numbers describe
    the rows THIS read returned (an unfiltered read is the whole outstanding set up to the
    200-row cap; a narrowed one is that view), and ``truncated`` says the numbers are a
    floor rather than a count.
    """

    verdicts = brain_hold.hold_verdicts(
        context, using=using, pages=pages, claims=claims, edits=edits
    )
    counts = {"pages": 0, "claims": 0, "edits": 0}
    by_mode: dict[str, int] = {}
    pages_by_group: dict[str, int] = {group: 0 for group in QUEUE_GROUPS}
    for rows, kind, keys in (
        (page_rows, "pages", [brain_hold.page_key(page.id) for page in pages]),
        (claim_rows, "claims", [brain_hold.claim_key(claim.id) for claim in claims]),
        (edit_rows, "edits", [brain_hold.edit_key(edit.id) for edit in edits]),
    ):
        for row, key in zip(rows, keys):
            verdict = verdicts.get(key)
            if verdict is None:
                continue
            row["hold"] = verdict.as_wire()
            counts[kind] += 1
            by_mode[verdict.mode] = by_mode.get(verdict.mode, 0) + 1
    for row, page in zip(page_rows, pages):
        if "hold" in row:
            group = _PAGE_TYPE_GROUPS.get(page.page_type, QUEUE_OTHER_GROUP)
            pages_by_group[group] += 1
    return {
        "total": sum(counts.values()),
        "by_mode": by_mode,
        **counts,
        "pages_by_group": pages_by_group,
        "truncated": truncated,
    }


def review_queue(
    context: KnowledgeRequestContext,
    *,
    query: str = "",
    group: str = "",
    page_type: str = "",
    with_holds: bool = True,
) -> BrainReviewQueue:
    """Pending proposals, bounded and navigable: a true count, facets and three filters.

    A proposal leaves the queue when it has a decision. Claims of a still-proposed
    page ride along with their page and are decided with it.

    ``total`` counts the pending rows of every kind a person could still reach — the
    same status, decision and source-backed predicates as the rows — before the cap
    and before any filter: source-backed rows never appear, so counting them would
    overstate the one number this read exists to make honest. ``truncated`` is true
    when the 200-per-list cap withheld rows that match THIS request. ``facets`` are
    the pending PAGE counts per catalog group, unfiltered, so the chips do not
    flicker: ``sum(facets)`` plus the pending claims and edits is ``total``.

    The three filters narrow every kind by the page a row belongs to: a page by its
    own title, slug and type; a claim or an edit by its page's type and by its own
    text (or title and reason) plus its page's slug and title. They are applied
    before the cap, so a filtered view can reach every row.

    A page row also carries ``summary`` (:func:`page_row_summary`), one plain line from that
    page's proposed body, so a person scanning the list reads what each page says. The body
    is already loaded for the row, so the excerpt costs no query and changes no other field.

    The counts and the rows use the same predicates and one ``_source_backed_page_ids``
    result inside one tenant atomic unit; that classification is bounded to the pages a
    pending row belongs to, so the queue costs the proposal set and not the library.
    READ COMMITTED means a concurrent write can still land between statements, which a
    queue tolerates.

    ``with_holds`` adds Mark's 2026-11-09 hold verdict (``brain_hold``): each returned row
    gains ``hold`` when it is held, and the payload gains ``holds`` — the held counts for
    the rows THIS read returned, so a narrowed read under-reports relative to the whole
    queue and ``truncated`` is the floor signal. It never removes a row and never decides
    one. ``brain_proposal_existence`` passes ``with_holds=False`` and keeps paying four
    cheap counts.
    """

    _validate_context(context, write=False)
    query, group, page_type = _queue_wanted(query, group, page_type)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        org = context.organization_id
        source_page_ids = _source_page_ids_among(
            context, using=alias, page_ids=_proposal_page_ids(context)
        )
        pending_pages = (
            BrainPage.objects.for_organization(org)
            .filter(status=BrainPage.Status.PROPOSED, review_decisions__isnull=True)
            .exclude(id__in=source_page_ids)
        )
        pending_claims = (
            BrainClaim.objects.for_organization(org)
            .filter(
                status=BrainClaim.Status.PROPOSED,
                page__status=BrainPage.Status.ACCEPTED,
                review_decisions__isnull=True,
            )
            .exclude(page_id__in=source_page_ids)
        )
        pending_edits = _pending_edit_queryset(
            context, using=alias, source_page_ids=source_page_ids
        )
        pages_total = pending_pages.count()
        claims_total = pending_claims.count()
        edits_total = pending_edits.count()
        matching_pages = _filter_queue_pages(
            pending_pages, query=query, group=group, page_type=page_type
        )
        matching_claims = _filter_queue_claims(
            pending_claims, query=query, group=group, page_type=page_type
        )
        matching_edits = _filter_queue_edits(
            pending_edits, query=query, group=group, page_type=page_type
        )
        matched = matching_pages.count() + matching_claims.count() + matching_edits.count()
        pages = list(
            matching_pages.annotate(
                queue_rank=_queue_group_rank(),
                link_count=Count("incoming_links", distinct=True)
                + Count("outgoing_links", distinct=True),
            )
            .order_by("queue_rank", "-link_count", "title", "slug")
            .prefetch_related("claims")[:MAX_QUEUE_ROWS]
        )
        claims = list(matching_claims.select_related("page")[:MAX_QUEUE_ROWS])
        # The claims are prefetched with the page because the hold verdict reads a page
        # proposal's pending claims: without it, every pending edit costs one more query
        # (measured: 20 -> 27 statements at five edits) and the queue's cost would scale
        # with the number of edits instead of staying flat.
        edits = list(
            matching_edits.select_related("page").prefetch_related("page__claims")[:MAX_QUEUE_ROWS]
        )
        shown = len(pages) + len(claims) + len(edits)
        page_rows: list[dict[str, Any]] = [
            {
                "page_id": str(page.id),
                "slug": page.slug,
                "title": page.title,
                # The body is already loaded for this row, so the excerpt is free.
                "summary": page_row_summary(page.body),
                "page_type": page.page_type,
                "author_kind": page.author_kind,
                "author_ref": page.author_ref,
                "claims": [
                    {"claim_id": str(c.id), "text": c.text, "source_ref": c.source_ref}
                    for c in page.claims.all()
                    if not str(c.source_ref or "").startswith(
                        "brain_page_unlinked:integration-outcome-"
                    )
                ],
            }
            for page in pages
        ]
        claim_rows: list[dict[str, Any]] = [
            {
                "claim_id": str(claim.id),
                "page_slug": claim.page.slug,
                "text": claim.text,
                "source_ref": claim.source_ref,
            }
            for claim in claims
        ]
        payload: BrainReviewQueue = {
            "pages": page_rows,
            "claims": claim_rows,
            "edits": [_edit_payload(edit) for edit in edits],
            "total": pages_total + claims_total + edits_total,
            "truncated": matched > shown,
            "facets": _queue_facets(pending_pages),
        }
        if with_holds:
            payload["holds"] = _hold_counts(
                context,
                using=alias,
                pages=pages,
                claims=claims,
                edits=edits,
                page_rows=page_rows,
                claim_rows=claim_rows,
                edit_rows=payload["edits"],
                truncated=matched > shown,
            )
        return payload


def pending_edits(context: KnowledgeRequestContext) -> list[dict[str, Any]]:
    """Proposed edits to accepted pages, oldest first; a decision removes one."""

    _validate_context(context, write=False)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        edits = _pending_edit_queryset(
            context,
            using=alias,
            source_page_ids=_source_page_ids_among(
                context, using=alias, page_ids=_pending_edit_page_ids(context)
            ),
        ).select_related("page")[:MAX_QUEUE_ROWS]
        return [_edit_payload(edit) for edit in edits]


class HoldReportRow(TypedDict):
    """One outstanding proposal a hold would keep for a person, with the reason."""

    kind: str
    proposal_id: str
    page_id: str
    page_slug: str
    title: str
    page_type: str
    mode: str
    reason: str
    evidence: str


def outstanding_holds(context: KnowledgeRequestContext, *, limit: int = 0) -> dict[str, Any]:
    """Every outstanding proposal a hold would keep for a person, and the policy behind it.

    Read only: nothing here accepts, dismisses, decides or writes. The pending predicates
    are :func:`review_queue`'s own, so the report and the queue cannot disagree about what
    is outstanding. ``limit`` bounds each kind's rows examined (0 = everything), and every
    count is then over the examined window, which ``limited`` states. Held rows are listed
    one per row with the mode that decided it, so a row held for more than one reason
    appears under the first mode in ``brain_hold.HOLD_MODES`` order.
    """

    _validate_context(context, write=False)
    if limit < 0:
        raise KnowledgeServiceError("limit must be a nonnegative whole number")
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        org = context.organization_id
        source_page_ids = _source_page_ids_among(
            context, using=alias, page_ids=_proposal_page_ids(context)
        )
        pending_pages = (
            BrainPage.objects.for_organization(org)
            .filter(status=BrainPage.Status.PROPOSED, review_decisions__isnull=True)
            .exclude(id__in=source_page_ids)
            .prefetch_related("claims")
            .order_by("page_type", "slug", "id")
        )
        pending_claims = (
            BrainClaim.objects.for_organization(org)
            .filter(
                status=BrainClaim.Status.PROPOSED,
                page__status=BrainPage.Status.ACCEPTED,
                review_decisions__isnull=True,
            )
            .exclude(page_id__in=source_page_ids)
            .select_related("page")
            .order_by("page__slug", "id")
        )
        pending_edits = (
            _pending_edit_queryset(context, using=alias, source_page_ids=source_page_ids)
            .select_related("page")
            .prefetch_related("page__claims")
            .order_by("page__slug", "id")
        )
        totals = {
            "pages": pending_pages.count(),
            "claims": pending_claims.count(),
            "edits": pending_edits.count(),
        }
        window = slice(None) if limit == 0 else slice(0, limit)
        pages = list(pending_pages[window])
        claims = list(pending_claims[window])
        edits = list(pending_edits[window])
        limited = (
            len(pages) < totals["pages"]
            or len(claims) < totals["claims"]
            or len(edits) < totals["edits"]
        )
        policy = brain_hold.read_policy(context, using=alias)
        verdicts = brain_hold.hold_verdicts(
            context, using=alias, pages=pages, claims=claims, edits=edits, policy=policy
        )
        rows: list[HoldReportRow] = []
        for kind, items, key_of, title_of in (
            ("page", pages, lambda page: brain_hold.page_key(page.id), lambda page: page.title),
            (
                "claim",
                claims,
                lambda claim: brain_hold.claim_key(claim.id),
                lambda claim: claim.text,
            ),
            ("edit", edits, lambda edit: brain_hold.edit_key(edit.id), lambda edit: edit.title),
        ):
            for item in items:
                verdict = verdicts.get(key_of(item))
                if verdict is None:
                    continue
                page = item.page if kind != "page" else item
                rows.append(
                    {
                        "kind": kind,
                        "proposal_id": str(item.id),
                        "page_id": str(page.id),
                        "page_slug": page.slug,
                        "title": str(title_of(item)),
                        "page_type": page.page_type,
                        "mode": verdict.mode,
                        "reason": verdict.reason,
                        "evidence": verdict.evidence,
                    }
                )
        order = {
            mode: rank
            for rank, mode in enumerate((*brain_hold.HOLD_MODES, brain_hold.POLICY_INVALID))
        }
        rows.sort(
            key=lambda row: (order.get(row["mode"], len(order)), row["page_slug"], row["kind"])
        )
        counts: dict[str, int] = {}
        for row in rows:
            counts[row["mode"]] = counts.get(row["mode"], 0) + 1
        return {
            "organization_id": str(org),
            "policy": {
                "modes": list(policy.ordered_modes),
                "policy_invalid": policy.invalid,
                "defect": policy.defect,
                "present": policy.present,
            },
            "outstanding": {**totals, "total": sum(totals.values())},
            "held_total": len(rows),
            "counts": counts,
            "rows": rows,
            "limited": limited,
        }


def _lock_proposal(
    context: KnowledgeRequestContext,
    *,
    page_id: UUID | str,
    claim_id: UUID | str | None,
    edit_id: UUID | str | None,
    with_claims: bool | None,
    page_slug: str | None = None,
) -> LockedProposal:
    if claim_id is not None and edit_id is not None:
        raise KnowledgeServiceError("accept one proposal at a time: a claim or an edit")
    if with_claims is not None and (
        type(with_claims) is not bool or claim_id is not None or edit_id is not None
    ):
        raise KnowledgeServiceError("with_claims must be a boolean for a page proposal only")
    page = _locked_page(context, page_id)
    if page_slug is not None and page.slug != page_slug:
        raise KnowledgeServiceError("page_id and page_slug must name the same page")
    children = list(
        BrainClaim.objects.for_organization(context.organization_id)
        .select_for_update(of=("self",), no_key=True)
        .filter(page=page)
        .order_by("id")
    )
    _require_native_page(context, page, using=current_tenant_db_alias())
    decided = frozenset(
        BrainReviewDecision.objects.for_organization(context.organization_id)
        .filter(page=page, claim__isnull=False)
        .values_list("claim_id", flat=True)
    )
    edit = None
    kind: Literal["page", "claim", "edit"]
    if edit_id is not None:
        edit = _locked_edit(context, page, edit_id)
        if page.status != BrainPage.Status.ACCEPTED:
            raise BrainReviewConflict("only an accepted page can take an edit")
        kind = "edit"
        selected = []
    elif claim_id is not None:
        claim = next((c for c in children if str(c.id) == str(claim_id)), None)
        if claim is None:
            raise KnowledgeNotFound("no such proposal")
        _require_pending_claim(page, claim)
        kind = "claim"
        selected = [claim]
    else:
        _require_pending_page(page)
        kind = "page"
        selected = [
            c for c in children if c.status == BrainClaim.Status.PROPOSED and c.id not in decided
        ]
    revisions = BrainPageRevision.objects.for_organization(context.organization_id).filter(
        page=page
    )
    latest = revisions.order_by("-version").first()
    base = latest
    if edit is not None:
        if edit.base_version != (latest.version if latest else 0):
            raise BrainReviewConflict(
                "this edit was written against an older version; propose it again"
            )
        base = revisions.filter(version=edit.base_version).first()
        if base is None or latest is None or base.id != latest.id:
            raise BrainReviewConflict(PREVIEW_CONFLICT)
    elif kind == "page" and (
        latest is not None or any(c.status == BrainClaim.Status.ACCEPTED for c in children)
    ):
        raise BrainReviewConflict(PREVIEW_CONFLICT)
    from .business_pages import authorize_sources
    authorize_sources(context, page.business_metadata, historical=kind != "page")
    return LockedProposal(
        page,
        children,
        selected,
        edit,
        kind,
        (True if with_claims is None else with_claims) if kind == "page" else None,
        decided,
        base,
    )


def proposal_preview(
    context: KnowledgeRequestContext,
    *,
    page_id: UUID | str,
    claim_id: UUID | str | None = None,
    edit_id: UUID | str | None = None,
    with_claims: bool | None = None,
    reviewer_role: str | None = None,
    page_slug: str | None = None,
) -> BrainProposalPreview:
    """Read one complete authorized native proposal; no application rows are written."""
    _validate_context(context, write=False)
    _require_reviewer_entry(context, reviewer_role)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        locked = _lock_proposal(
            context,
            page_id=page_id,
            claim_id=claim_id,
            edit_id=edit_id,
            with_claims=with_claims,
            page_slug=page_slug,
        )
        _require_reviewer_for_page(context, reviewer_role, locked.page)
        if locked.edit is not None and locked.edit.proposed_source_state is not None:
            _require_reviewer_role(reviewer_role)
        return _build_preview(context, locked, reviewer_role)


def _write_revision(
    context: KnowledgeRequestContext,
    page: BrainPage,
    *,
    snapshot: PageSnapshot,
    reason: str = "",
) -> BrainPageRevision:
    _require_native_page(context, page, using=current_tenant_db_alias())
    from .business_pages import authorize_sources
    authorize_sources(context, snapshot["business_metadata"], historical=True)
    latest = (
        BrainPageRevision.objects.for_organization(context.organization_id)
        .filter(page=page)
        .order_by("-version")
        .first()
    )
    return BrainPageRevision.objects.create(
        organization_id=context.organization_id,
        page=page,
        version=(latest.version + 1) if latest else 1,
        page_type=snapshot["page_type"],
        title=snapshot["title"],
        body=snapshot["body"],
        business_metadata=snapshot["business_metadata"],
        source_state=snapshot["source_state"],
        as_of=datetime.fromisoformat(snapshot["as_of"]),
        claims=[
            {
                "id": c["claim_id"],
                "text": c["text"],
                "source_ref": c["source_ref"],
                "observed_at": c["observed_at"],
                "confidence": c["confidence"],
            }
            for c in snapshot["claims"]
        ],
        accepted_by=context.actor_id,
        reason=reason,
    )


def _locked_page(context, page_id) -> BrainPage:
    # Use FOR NO KEY UPDATE (matching lifecycle.py:791-798): review paths never
    # mutate PK/unique key columns on BrainPage/BrainClaim/BrainPageEdit, while
    # concurrent page accepts insert BrainLink FKs referencing other pages
    # (which acquire Postgres FOR KEY SHARE and deadlock against plain FOR UPDATE).
    page = (
        BrainPage.objects.for_organization(context.organization_id)
        .select_for_update(no_key=True)
        .filter(id=page_id)
        .first()
    )
    if page is None:
        raise KnowledgeNotFound("no such proposal")
    _require_native_page(context, page, using=current_tenant_db_alias())
    return page


def _locked_claim(context, page: BrainPage, claim_id) -> BrainClaim:
    claim = (
        BrainClaim.objects.for_organization(context.organization_id)
        .select_for_update(no_key=True)
        .filter(id=claim_id, page=page)
        .first()
    )
    if claim is None:
        raise KnowledgeNotFound("no such proposal")
    return claim


def _require_pending_page(page: BrainPage) -> None:
    if (
        page.status != BrainPage.Status.PROPOSED
        or page.review_decisions.filter(claim__isnull=True).exists()
    ):
        raise BrainReviewConflict("this page proposal was already decided")


def _require_pending_claim(page: BrainPage, claim: BrainClaim) -> None:
    if claim.status != BrainClaim.Status.PROPOSED or claim.review_decisions.exists():
        raise BrainReviewConflict("this claim proposal was already decided")
    if page.status != BrainPage.Status.ACCEPTED:
        raise BrainReviewConflict("accept the page before reviewing its claims alone")


def _latest_version(context, page: BrainPage) -> int:
    latest = (
        BrainPageRevision.objects.for_organization(context.organization_id)
        .filter(page=page)
        .order_by("-version")
        .first()
    )
    return latest.version if latest else 0


def _locked_edit(context, page: BrainPage, edit_id) -> BrainPageEdit:
    edit = (
        BrainPageEdit.objects.for_organization(context.organization_id)
        .select_for_update(no_key=True)
        .filter(id=edit_id, page=page)
        .first()
    )
    if edit is None:
        raise KnowledgeNotFound("no such proposal")
    if edit.status != BrainPageEdit.Status.PROPOSED:
        raise BrainReviewConflict("this edit proposal was already decided")
    return edit


def propose_page_edit(
    context: KnowledgeRequestContext,
    *,
    slug: str,
    title: str,
    body: str,
    reason: str,
    reviewer_role: str | None = None,
    proposed_source_state: SourceState | None = None,
    reconcile_hash: str = "",
) -> dict[str, Any]:
    """Propose new text for an ACCEPTED page. Nothing changes until a person accepts it.

    The edit records the revision version it was written against; accepting it
    after another revision landed is refused as stale rather than overwriting.

    An agent actor proposes without a role (it can never accept). A person actor
    must carry an administrator ``reviewer_role``; absent or lower is refused.
    """

    _validate_context(context, write=True)
    is_agent = context.actor_id.lower().startswith(NON_PERSON_ACTOR_PREFIXES)
    if not is_agent:
        _require_reviewer_entry(context, reviewer_role)
    if not str(reason or "").strip():
        raise KnowledgeServiceError("an edit needs a reason")
    if not str(title or "").strip():
        raise KnowledgeServiceError("an edit needs a title")
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        page = (
            BrainPage.objects.for_organization(context.organization_id)
            .select_for_update(no_key=True)
            .filter(slug=str(slug or "").strip(), status=BrainPage.Status.ACCEPTED)
            .first()
        )
        if page is None:
            if not is_agent:
                _require_reviewer_role(reviewer_role)
            raise KnowledgeNotFound("no accepted page with that slug")
        if not is_agent:
            _require_reviewer_for_page(context, reviewer_role, page)
        _require_native_page(
            context,
            page,
            using=alias,
            not_found_message="no accepted page with that slug",
        )
        pending = BrainPageEdit.objects.for_organization(context.organization_id).filter(page=page, status=BrainPageEdit.Status.PROPOSED)
        if (proposed_source_state is not None and pending.exists()) or pending.filter(proposed_source_state__isnull=False).exists():
            raise BrainReviewConflict("conflicting pending proposal")
        base_source = source_state(page)
        if proposed_source_state is not None:
            if not is_agent:
                _require_reviewer_role(reviewer_role)
            reason = source_reason(base_source, proposed_source_state)
        edit = BrainPageEdit.objects.create(
            organization_id=context.organization_id,
            page=page,
            title=title,
            body=body,
            reason=reason,
            base_source_state=base_source.model_dump(mode="json"),
            proposed_source_state=proposed_source_state.model_dump(mode="json") if proposed_source_state else None,
            reconcile_hash=reconcile_hash,
            proposed_by=context.actor_id,
            base_version=_latest_version(context, page),
        )
        return {
            "edit_id": str(edit.id),
            "page_id": str(page.id),
            "base_version": edit.base_version,
            "status": edit.status,
        }


def restore_revision(
    context: KnowledgeRequestContext,
    *,
    slug: str,
    version: int,
    reason: str = "",
    reviewer_role: str | None = None,
) -> dict[str, Any]:
    """Restore an accepted page's text to an earlier revision, as a NEW revision.

    Person only. Title, body, type and as-of are copied from the chosen revision;
    the old revision is untouched and the new one is the next version. Claims are
    not un-accepted: the new revision freezes the claims accepted right now.
    """

    _validate_context(context, write=True)
    _require_reviewer_entry(context, reviewer_role)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        page = (
            BrainPage.objects.for_organization(context.organization_id)
            .select_for_update(no_key=True)
            .filter(slug=str(slug or "").strip(), status=BrainPage.Status.ACCEPTED)
            .first()
        )
        if page is None:
            _require_reviewer_role(reviewer_role)
            raise KnowledgeNotFound("no accepted page with that slug")
        _require_reviewer_for_page(context, reviewer_role, page)
        _require_native_page(
            context,
            page,
            using=alias,
            not_found_message="no accepted page with that slug",
        )
        source = (
            BrainPageRevision.objects.for_organization(context.organization_id)
            .filter(page=page, version=version)
            .first()
        )
        if source is None:
            raise KnowledgeNotFound("no such revision")
        children = list(
            BrainClaim.objects.for_organization(context.organization_id)
            .select_for_update(of=("self",), no_key=True)
            .filter(page=page)
            .order_by("id")
        )
        _require_native_page(
            context, page, using=alias, not_found_message="no accepted page with that slug"
        )
        accepted = sorted(
            (c for c in children if c.status == BrainClaim.Status.ACCEPTED),
            key=lambda c: (c.observed_at, str(c.id)),
        )
        snapshot = _page_snapshot(source, [_claim_snapshot(c) for c in accepted])
        current_source = source_state(page)
        restored_source = SourceState.model_validate(source.source_state) if source.source_state is not None else None
        effective_source = restored_source or SourceState(
            as_of=source.as_of, source_refs=None,
            confidence="" if current_source.confidence == "" else "unverified",
            last_verified=None, review_ttl=None,
        )
        if current_source != effective_source:
            _require_reviewer_role(reviewer_role)
        old_body = page.body or ""
        page.page_type = source.page_type
        page.title = source.title
        page.business_metadata = source.business_metadata
        page.body = source.body
        page.as_of = source.as_of
        source_fields = apply_source_state(page, effective_source)
        page.save(update_fields=["page_type", "title", "body", "business_metadata", "updated_at", *source_fields])
        if "[[" in old_body or "[[" in (page.body or ""):
            from .brain_links import sync_page_links

            sync_page_links(page)
        revision = _write_revision(
            context,
            page,
            snapshot=snapshot,
            reason=str(reason or "").strip() or f"restored from version {source.version}",
        )
        return {
            "page_id": str(page.id),
            "revision_version": revision.version,
            "restored_from_version": source.version,
        }


def accept(
    context: KnowledgeRequestContext,
    *,
    page_id: UUID | str,
    claim_id: UUID | str | None = None,
    edit_id: UUID | str | None = None,
    with_claims: bool | None = None,
    reviewer_role: str | None = None,
    preview_token: object = None,
    base_version: object = None,
    page_slug: str | None = None,
) -> AcceptResult:
    """Accept only the complete snapshot bound by a prior explicit preview."""
    _validate_context(context, write=True)
    _require_reviewer_entry(context, reviewer_role)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        if normalize_platform_role(reviewer_role) not in TENANT_ADMIN_ROLES:
            target_page = (
                BrainPage.objects.for_organization(context.organization_id)
                .filter(id=page_id)
                .first()
            )
            if target_page is None:
                _require_reviewer_role(reviewer_role)
            _require_reviewer_for_page(context, reviewer_role, target_page)
        locked = _lock_proposal(
            context,
            page_id=page_id,
            claim_id=claim_id,
            edit_id=edit_id,
            with_claims=with_claims,
            page_slug=page_slug,
        )
        if locked.edit is not None and locked.edit.proposed_source_state is not None:
            _require_reviewer_role(reviewer_role)
        preview = _build_preview(context, locked, reviewer_role)
        if preview_token is None or base_version is None:
            raise KnowledgeServiceError(PREVIEW_REQUIRED)
        if not isinstance(preview_token, str) or not re.fullmatch(
            r"bp1:[0-9a-f]{64}", preview_token
        ):
            raise KnowledgeServiceError("preview_token must be a valid proposal preview token")
        if type(base_version) is not int or base_version < 0:
            raise KnowledgeServiceError("base_version must be a nonnegative whole number")
        if base_version != preview["base"]["version"] or not constant_time_compare(
            preview_token, preview["preview_token"]
        ):
            raise BrainReviewConflict(PREVIEW_CONFLICT)
        page, edit = locked.page, locked.edit
        # Visibility and the cap are decided BEFORE any write, so a refusal
        # leaves the proposal exactly as it was (D50 clauses 4 and 6). A blank
        # or unknown level, a target that does not resolve and an acceptance
        # that would take the core over its cap are each refused here with the
        # measured number, and the recorded exception is enforced here too.
        _assert_visibility_resolves(context, page)
        assert_accept_within_cap(context, page=page, using=alias)
        decided: list[BrainClaim | None] = []
        if edit is not None:
            prior_body = page.body or ""
            page.title = preview["proposed"]["title"]
            page.body = preview["proposed"]["body"]
            source_fields = []
            if edit.proposed_source_state is not None:
                source_fields = apply_source_state(page, SourceState.model_validate(edit.proposed_source_state))
            page.save(update_fields=["title", "body", "updated_at", *source_fields])
            if "[[" in prior_body or "[[" in (page.body or ""):
                from .brain_links import sync_page_links

                sync_page_links(page)
        elif locked.kind == "page":
            page.status = BrainPage.Status.ACCEPTED
            page.save(update_fields=["status", "updated_at"])
            if "[[" in (page.body or ""):
                from .brain_links import sync_page_links

                sync_page_links(page)
            decided.append(None)
        if locked.with_claims is not False:
            for claim in locked.selected:
                claim.status = BrainClaim.Status.ACCEPTED
                claim.save(update_fields=["status", "updated_at"])
                decided.append(claim)
        revision = _write_revision(
            context, page, snapshot=preview["proposed"], reason=edit.reason if edit else ""
        )
        if edit is not None:
            edit.status = BrainPageEdit.Status.ACCEPTED
            edit.decided_by = context.actor_id
            edit.revision = revision
            edit.save(update_fields=["status", "decided_by", "revision", "updated_at"])
        for claim in decided:
            BrainReviewDecision.objects.create(
                organization_id=context.organization_id,
                page=page,
                claim=claim,
                outcome=BrainReviewDecision.Outcome.ACCEPTED,
                actor_id=context.actor_id,
                revision=revision,
            )
        result: AcceptResult = {
            "page_id": str(page.id),
            "revision_version": revision.version,
            "accepted_claims": [str(c.id) for c in decided if c is not None],
        }
        if edit is not None:
            result["edit_id"] = str(edit.id)
    # Publishing into the accepted-knowledge store the motions read is a separate,
    # reversible step that can NEVER undo a person's decision. It runs on commit,
    # outside this transaction, through Django's robust callback: an exception is
    # logged there instead of raised, so a serving-store failure cannot roll back
    # the acceptance. It is gated by the organization's
    # ``brain_publish_on_accept`` setting (default OFF), and the
    # ``publish_brain_pages`` command reconciles whatever this could not write from
    # the accepted pages themselves.
    page_id = page.id
    transaction.on_commit(
        lambda: _publish_accepted_page(context, page_id=page_id, using=alias),
        using=alias,
        robust=True,
    )
    return result


def _publish_accepted_page(
    context: KnowledgeRequestContext, *, page_id: Any, using: str
) -> None:
    from .brain_publication import publish_after_accept

    publish_after_accept(context, page_id=page_id, using=using)


def dismiss(
    context: KnowledgeRequestContext,
    *,
    page_id: Any,
    claim_id: Any = None,
    edit_id: Any = None,
    reason: str = "",
    reviewer_role: str | None = None,
    page_slug: str | None = None,
) -> dict[str, Any]:
    """Dismiss a pending proposal. The row stays ``proposed`` and never becomes knowledge."""

    _validate_context(context, write=True)
    _require_reviewer_entry(context, reviewer_role)
    if edit_id is not None and claim_id is not None:
        raise KnowledgeServiceError("dismiss one proposal at a time: a claim or an edit")
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        if normalize_platform_role(reviewer_role) not in TENANT_ADMIN_ROLES:
            target_page = (
                BrainPage.objects.for_organization(context.organization_id)
                .filter(id=page_id)
                .first()
            )
            if target_page is None:
                _require_reviewer_role(reviewer_role)
            _require_reviewer_for_page(context, reviewer_role, target_page)
        page = _locked_page(context, page_id)
        if page_slug is not None and page.slug != page_slug:
            raise KnowledgeServiceError("page_id and page_slug must name the same page")
        if edit_id is not None:
            edit = _locked_edit(context, page, edit_id)
            edit.status = BrainPageEdit.Status.DISMISSED
            edit.decided_by = context.actor_id
            edit.save(update_fields=["status", "decided_by", "updated_at"])
            return {"page_id": str(page.id), "edit_id": str(edit.id), "claim_id": None}
        claim = None
        if claim_id is None:
            _require_pending_page(page)
        else:
            claim = _locked_claim(context, page, claim_id)
            _require_pending_claim(page, claim)
        BrainReviewDecision.objects.create(
            organization_id=context.organization_id,
            page=page,
            claim=claim,
            outcome=BrainReviewDecision.Outcome.DISMISSED,
            actor_id=context.actor_id,
            reason=reason,
        )
        return {"page_id": str(page.id), "claim_id": str(claim.id) if claim else None}


DEFAULT_TTL_BY_TYPE: dict[str, int] = {
    "pricing": 30,
    "competitor": 45,
    "battle-card": 45,
    "buying-signal": 60,
    "goal-metric": 30,
}


def verify_accepted_page(
    context: KnowledgeRequestContext,
    *,
    slug: str,
    verified: bool = True,
    review_ttl: int | None = None,
    reason: str = "",
    reviewer_role: str | None = None,
) -> dict[str, Any]:
    """Stamp or clear human verification (last_verified + review_ttl) on a visible accepted page without altering authorship."""

    _validate_context(context, write=True)
    _require_reviewer_entry(context, reviewer_role)
    if not isinstance(verified, bool):
        raise KnowledgeServiceError("verified must be a boolean")
    if review_ttl is not None:
        if isinstance(review_ttl, bool) or not isinstance(review_ttl, int) or not 1 <= review_ttl <= 3650:
            raise KnowledgeServiceError("review_ttl must be between 1 and 3650 days")
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        page = (
            BrainPage.objects.for_organization(context.organization_id)
            .select_for_update(no_key=True)
            .filter(slug=str(slug or "").strip(), status=BrainPage.Status.ACCEPTED)
            .first()
        )
        if page is None:
            _require_reviewer_role(reviewer_role)
            raise KnowledgeNotFound("no accepted page with that slug")
        _require_reviewer_for_page(context, reviewer_role, page)
        _require_native_page(
            context,
            page,
            using=alias,
            not_found_message="no accepted page with that slug",
        )
        _assert_visibility_resolves(context, page)
        from .brain_visibility import page_is_visible, reader_identity
        from users.models import Organization

        organization = Organization.objects.using(alias).filter(id=context.organization_id).first()
        if not page_is_visible(page, reader_identity(context), organization=organization)[0]:
            raise KnowledgeNotFound("no accepted page with that slug")

        today = timezone.now().date()
        effective_ttl = (
            review_ttl
            if review_ttl is not None
            else (page.review_ttl or DEFAULT_TTL_BY_TYPE.get(page.page_type, 90))
        )
        target_verified_date = today if verified else None
        update_fields = ["last_verified", "review_ttl", "updated_at"]
        if verified and page.business_metadata is not None:
            from .business_pages import BusinessMetadata

            meta = dict(page.business_metadata)
            if not meta.get("sources"):
                raise KnowledgeServiceError(
                    "curated business_metadata pages without sources cannot stamp last_verified"
                )
            meta["last_verified"] = today.isoformat()
            meta["review_ttl"] = effective_ttl
            if meta.get("confidence") in ("unverified", "agent-inferred"):
                meta["confidence"] = "human-stated"
            validated = BusinessMetadata.model_validate(meta)
            page.business_metadata = validated.model_dump(mode="json")
            page.confidence = validated.confidence
            update_fields.extend(["business_metadata", "confidence"])
        elif verified and page.confidence in ("", "unverified", "agent-inferred"):
            page.confidence = "human-stated"
            update_fields.append("confidence")

        page.last_verified = target_verified_date
        page.review_ttl = effective_ttl
        page.save(update_fields=update_fields)
        accepted_claims = sorted(
            BrainClaim.objects.for_organization(context.organization_id)
            .filter(page=page, status=BrainClaim.Status.ACCEPTED),
            key=lambda c: (c.observed_at, str(c.id)),
        )
        snapshot = _page_snapshot(page, [_claim_snapshot(c) for c in accepted_claims])
        default_reason = (
            f"verified by {context.actor_id} on {today.isoformat()}"
            if verified
            else f"cleared last_verified by {context.actor_id} on {today.isoformat()}"
        )
        revision = _write_revision(
            context,
            page,
            snapshot=snapshot,
            reason=str(reason or "").strip() or default_reason,
        )
        page_id = page.id
    transaction.on_commit(
        lambda: _publish_accepted_page(context, page_id=page_id, using=alias),
        using=alias,
        robust=True,
    )
    return {
        "page_id": str(page.id),
        "slug": page.slug,
        "verified": verified,
        "last_verified": today.isoformat() if verified else None,
        "review_ttl": effective_ttl,
        "confidence": page.confidence,
        "revision_version": revision.version,
    }


def accept_pending_tending_links(
    context: KnowledgeRequestContext,
    *,
    reviewer_role: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Batch-accept unheld nightly link-tending proposals through canonical preview + accept."""

    _validate_context(context, write=True)
    _require_reviewer_entry(context, reviewer_role)
    _require_reviewer_role(reviewer_role)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise KnowledgeServiceError("limit must be between 1 and 200")
    queue = review_queue(context)
    accepted_slugs: list[str] = []
    skipped_held = 0
    skipped_stale = 0
    for row in queue.get("edits", []):
        reason = str(row.get("reason") or "")
        if "[dreaming-tending:" not in reason or ": link." not in reason:
            continue
        if row.get("hold") is not None:
            skipped_held += 1
            continue
        if len(accepted_slugs) >= limit:
            break
        try:
            prev = proposal_preview(
                context,
                page_id=row["page_id"],
                edit_id=row["edit_id"],
                reviewer_role=reviewer_role,
                page_slug=row.get("page_slug"),
            )
            accept(
                context,
                page_id=row["page_id"],
                edit_id=row["edit_id"],
                reviewer_role=reviewer_role,
                preview_token=prev["preview_token"],
                base_version=prev["base"]["version"],
                page_slug=row.get("page_slug"),
            )
            accepted_slugs.append(str(row.get("page_slug") or row["page_id"]))
        except BrainReviewConflict:
            skipped_stale += 1
    return {
        "accepted_count": len(accepted_slugs),
        "accepted_slugs": accepted_slugs,
        "skipped_held_count": skipped_held,
        "skipped_stale_count": skipped_stale,
    }


__all__ = [
    "BrainReviewConflict",
    "HoldReportRow",
    "accept",
    "accept_pending_tending_links",
    "dismiss",
    "proposal_preview",
    "propose_claim",
    "propose_page",
    "outstanding_holds",
    "pending_edits",
    "propose_page_edit",
    "restore_revision",
    "review_queue",
    "verify_accepted_page",
]
