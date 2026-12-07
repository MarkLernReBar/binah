"""Lens-aware proposal existence and bounded summary projection.

The accepted read boundary (:mod:`brain_reads`) answers only with accepted
knowledge, which is correct but incomplete for a conversation: a person can ask
"what do we know about Acme?" while the only material is a pending proposal.
The review queue (:mod:`brain_review`) knows about proposals but is an
administrator surface that operates on a known page id.

This module owns the missing projection for a caller bound to a trusted actor:
*does an unaccepted proposal exist for this subject, may THIS actor know about
it, and what is its bounded summary?* It is a presence projection, never a read
path:

* it returns no proposal body text and no page title unless the proposal is
  inside the actor's resolved Context Profile lens;
* it never accepts, dismisses or mutates anything;
* it reports ``proposed_only`` for a visible proposal, ``none`` when no
  proposal exists, and ``not_visible`` when proposals may exist but the actor
  may not know about them -- so a caller can never say "there is nothing on
  this" merely because proposals are excluded from accepted reads.

Reuse, not a second implementation, is the rule. Candidate discovery goes
through ``brain_review.review_queue`` / ``brain_review.pending_edits``, which
already exclude decided proposals and source-backed pages. The bounded summary
is built by the same ``_lock_proposal`` + ``_build_preview`` primitives that
serve the administrator preview, with the reviewer gate removed because this
projection is deliberately available to non-administrators. The lens is the
resolved Context Profile lens (the same normalizer and source/dimension rules
the accepted workspace uses), and a proposed claim or edit on an accepted page
also has to pass the accepted read boundary for that page.

The visibility decision and summary composition are deliberately pure
(:func:`decide_proposal_existence`), so the governed rules can be tested without
a database while the database adapter only materializes candidates.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import re
import uuid
from typing import Any, Literal, Mapping, Sequence, TypedDict

from django.db import transaction
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias
from users.access_roles import TENANT_ADMIN_ROLES

from . import brain_reads, brain_review
from .brain_proposal_preview import _build_preview
from .context_profile_lenses import (
    context_profile_lens_resolver_available,
    resolve_context_profile_lens,
)
from .models import BrainClaim, BrainPage
from .services import (
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _validate_context,
)

SCHEMA_VERSION = "brain-proposal-existence.v1"
ACCEPTANCE_ROLE = "organization_admin"
ACCEPTANCE_ROUTE = "POST /api/v1/organization-knowledge/brain/review-queue/decision/"
MAX_SUMMARY_CHARS = 280
MAX_SUMMARY_TITLE_CHARS = 160

ProposalKind = Literal["page", "claim", "edit"]


class ProposalAcceptance(TypedDict):
    """Who can accept, never a named person, and through which route."""

    role: str
    role_keys: list[str]
    route: str


class ProposedOnly(TypedDict):
    schema_version: Literal["brain-proposal-existence.v1"]
    status: Literal["proposed_only"]
    summary: str
    proposal_kind: ProposalKind
    proposal_count: int
    can_accept: ProposalAcceptance


class NoProposal(TypedDict):
    schema_version: Literal["brain-proposal-existence.v1"]
    status: Literal["none"]


class NotVisible(TypedDict):
    schema_version: Literal["brain-proposal-existence.v1"]
    status: Literal["not_visible"]


ProposalExistence = ProposedOnly | NoProposal | NotVisible


@dataclass(frozen=True)
class ProposalCandidate:
    """One materialized proposal, already safe to summarize.

    ``title`` is the proposed title from the canonical preview. An empty title
    means a preview could not be completed; the candidate still counts as an
    existing proposal so the caller is never told ``none``.
    """

    kind: ProposalKind
    page_type: str = ""
    title: str = ""
    folder: str = ""
    source_refs: frozenset[str] = frozenset()
    pending_claim_count: int = 0
    accepted_base_visible: bool = True
    order: str = ""


@dataclass(frozen=True)
class _Candidate:
    kind: ProposalKind
    page_id: uuid.UUID
    page_slug: str
    claim_id: uuid.UUID | None
    edit_id: uuid.UUID | None
    text: str
    sort_key: tuple[str, int, str]


_KIND_ORDER = {"page": 0, "claim": 1, "edit": 2}


def _acceptance() -> ProposalAcceptance:
    return {
        "role": ACCEPTANCE_ROLE,
        "role_keys": sorted(TENANT_ADMIN_ROLES),
        "route": ACCEPTANCE_ROUTE,
    }


def _source_type(source_ref: str) -> str:
    """Map a claim receipt prefix onto the lens ``source_type`` selector.

    Brain claims carry a free-form ``source_ref`` such as ``doc:board-deck`` or
    ``hubspot:123``. The accepted workspace's source selectors are
    ``publisher:``, ``authority:``, ``claim_type:`` and ``source_type:``; the
    prefix is the only Brain fact that corresponds to a real source selector, so
    it becomes ``source_type:<prefix>``. An unprefixed receipt is its own
    ``brain`` source type rather than an empty selector.
    """

    prefix = str(source_ref or "").strip().lower().partition(":")[0]
    token = re.sub(r"[^a-z0-9_.-]+", "-", prefix).strip(".-")
    return token or "brain"


def _proposal_dimensions(page_type: str, folder: str = "") -> dict[str, list[str]]:
    """The dimensions a Brain proposal can answer for the profile lens.

    Brain pages do not carry the accepted lifecycle's ``context_dimensions``.
    Their real, on-row dimensions are the page type and the filing folder, so
    those are the dimensions the lens is applied to. Any profile that includes a
    different dimension fails closed (the proposal is outside the lens) instead
    of being treated as matching.
    """

    normalized_type = str(page_type or "").strip().lower()
    dimensions = {"page_type": [normalized_type]} if normalized_type else {}
    normalized_folder = str(folder or "").strip().lower().replace(" ", "_")
    if normalized_folder:
        dimensions["folder"] = [normalized_folder]
    return dimensions


def _lens_admits(
    page_type: str,
    folder: str,
    source_refs: frozenset[str] | set[str],
    lens: Mapping[str, Any] | None,
) -> bool:
    """Apply the resolved Context Profile lens to one proposal.

    Same semantics as the accepted workspace: an excluded dimension or source
    removes the row, an include list must match every key it names, a suppressed
    source is refused, a declared eligible set must intersect the proposal's
    sources, a zero weight refuses, and a required source that the proposal does
    not carry refuses the whole proposal. A proposal is never "inherited" as
    unscoped because every Brain page carries its page type. No lens means no
    proposal may be revealed.
    """

    if lens is None:
        return False
    dimensions = _proposal_dimensions(page_type, folder)
    profile_dimensions = lens["dimensions"]
    include = profile_dimensions["include"]
    exclude = profile_dimensions["exclude"]
    for key, values in dimensions.items():
        if set(values) & set(exclude.get(key, ())):
            return False
    for key, required_values in include.items():
        values = dimensions.get(key, ())
        if not values or not set(values) & set(required_values):
            return False
    selectors = {f"source_type:{_source_type(ref)}" for ref in source_refs}
    rules = lens["sources"]
    if selectors & set(rules["suppressed"]):
        return False
    eligible = set(rules["eligible"])
    if eligible and not selectors & eligible:
        return False
    if any(weight == 0 for selector, weight in rules["weights"].items() if selector in selectors):
        return False
    required_sources = set(rules["required"])
    if required_sources and not required_sources <= selectors:
        return False
    return True


def _bounded_summary(candidate: ProposalCandidate) -> str | None:
    """Compose the bounded, non-factual summary for one visible proposal.

    The summary names the proposed title, kind and pending claim count. It
    deliberately never includes body text: a proposal is not established
    knowledge, so the caller cannot restate a paragraph of it as fact.
    """

    title = " ".join(str(candidate.title or "").split())[:MAX_SUMMARY_TITLE_CHARS]
    if not title:
        return None
    page_type = str(candidate.page_type or "").strip().lower()
    if candidate.kind == "page":
        summary = f'Proposed {page_type or "knowledge"} page "{title}" is waiting for review'
    elif candidate.kind == "claim":
        summary = f'A proposed claim on "{title}" is waiting for review'
    else:
        summary = f'A proposed edit to "{title}" is waiting for review'
    if candidate.pending_claim_count:
        noun = "claim" if candidate.pending_claim_count == 1 else "claims"
        summary += f" with {candidate.pending_claim_count} proposed {noun}"
    summary += ". Nothing has been accepted yet."
    if len(summary) > MAX_SUMMARY_CHARS:
        summary = summary[: MAX_SUMMARY_CHARS - 3].rstrip() + "..."
    return summary


def decide_proposal_existence(
    *,
    proposals: Sequence[ProposalCandidate],
    lens: Mapping[str, Any] | None,
) -> ProposalExistence:
    """Pure decision: two candidates in, one closed result out.

    ``proposals`` must already be the set that matched the caller's subject and
    already carry the accepted-base visibility of any accepted page they propose
    against. The lens may be ``None`` (unresolvable), in which case an existing
    proposal is reported as ``not_visible`` rather than ``none``.
    """

    if not proposals:
        return {"schema_version": SCHEMA_VERSION, "status": "none"}
    visible = sorted(
        (
            proposal
            for proposal in proposals
            if proposal.accepted_base_visible
            and _lens_admits(
                proposal.page_type,
                proposal.folder,
                proposal.source_refs,
                lens,
            )
        ),
        key=lambda proposal: (proposal.order, _KIND_ORDER[proposal.kind], proposal.title),
    )
    if not visible:
        return {"schema_version": SCHEMA_VERSION, "status": "not_visible"}
    for proposal in visible:
        summary = _bounded_summary(proposal)
        if summary is None:
            continue
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "proposed_only",
            "summary": summary,
            "proposal_kind": proposal.kind,
            "proposal_count": len(visible),
            "can_accept": _acceptance(),
        }
    # Something exists and is inside the lens, but no complete summary could be
    # built. Fail closed instead of claiming there is nothing.
    return {"schema_version": SCHEMA_VERSION, "status": "not_visible"}


def _resolve_lens(
    context: KnowledgeRequestContext,
    *,
    profile_ref: str,
    using: str,
) -> Mapping[str, Any] | None:
    """Resolve and normalize the caller's Context Profile lens, or fail closed."""

    from users.models import Organization

    from .lifecycle import _normalize_selection_lens

    ref = str(profile_ref or "").strip()
    if not ref:
        raise KnowledgeServiceError("profile_ref must contain a non-whitespace value")
    if not context_profile_lens_resolver_available():
        return None
    organization = Organization.objects.using(using).filter(id=context.organization_id).first()
    if organization is None:
        return None
    resolved = resolve_context_profile_lens(organization, ref)
    if resolved is None:
        return None
    return _normalize_selection_lens(resolved.selection_lens)


def _candidates(context: KnowledgeRequestContext) -> list[_Candidate]:
    """Reuse the review queue's proposal rules instead of restating them."""

    # ``with_holds=False``: this read answers "is anything proposed about X", and the hold
    # verdict (``brain_hold``) is not part of that answer, so it does not pay for it.
    queue = brain_review.review_queue(context, with_holds=False)
    out: list[_Candidate] = []
    for row in queue["pages"]:
        page_id = str(row["page_id"])
        out.append(
            _Candidate(
                kind="page",
                page_id=uuid.UUID(page_id),
                page_slug=str(row["slug"]),
                claim_id=None,
                edit_id=None,
                text=" ".join(str(claim.get("text") or "") for claim in row["claims"]),
                sort_key=(str(row["slug"]), _KIND_ORDER["page"], page_id),
            )
        )
    claim_rows = queue["claims"]
    page_ids_by_slug: dict[str, uuid.UUID] = {}
    if claim_rows:
        page_ids_by_slug = dict(
            BrainPage.objects.for_organization(context.organization_id)
            .filter(slug__in={str(row["page_slug"]) for row in claim_rows})
            .values_list("slug", "id")
        )
    for row in claim_rows:
        page_id = page_ids_by_slug.get(str(row["page_slug"]))
        if page_id is None:
            continue
        claim_id = str(row["claim_id"])
        out.append(
            _Candidate(
                kind="claim",
                page_id=page_id,
                page_slug=str(row["page_slug"]),
                claim_id=uuid.UUID(claim_id),
                edit_id=None,
                text=str(row["text"]),
                sort_key=(str(row["page_slug"]), _KIND_ORDER["claim"], claim_id),
            )
        )
    for row in brain_review.pending_edits(context):
        edit_id = str(row["edit_id"])
        out.append(
            _Candidate(
                kind="edit",
                page_id=uuid.UUID(str(row["page_id"])),
                page_slug=str(row["page_slug"]),
                claim_id=None,
                edit_id=uuid.UUID(edit_id),
                text=f"{row['title']} {row['reason']}",
                sort_key=(str(row["page_slug"]), _KIND_ORDER["edit"], edit_id),
            )
        )
    return out


def _page_sources(
    context: KnowledgeRequestContext, page_ids: set[uuid.UUID]
) -> dict[uuid.UUID, set[str]]:
    sources: dict[uuid.UUID, set[str]] = defaultdict(set)
    if not page_ids:
        return sources
    for page_id, source_ref in (
        BrainClaim.objects.for_organization(context.organization_id)
        .filter(page_id__in=page_ids)
        .values_list("page_id", "source_ref")
        .iterator(chunk_size=500)
    ):
        sources[page_id].add(str(source_ref))
    return sources


def _topic_matches(
    candidate: _Candidate,
    page: BrainPage,
    *,
    topic: str,
    page_slug: str,
) -> bool:
    if page_slug:
        return candidate.page_slug == page_slug
    needle = topic.casefold()
    haystacks = (
        page.title,
        page.slug,
        page.body,
        page.folder or "",
        candidate.text,
    )
    return any(needle in str(value).casefold() for value in haystacks)


def _accepted_base_visible(
    context: KnowledgeRequestContext,
    page: BrainPage,
    *,
    using: str,
    now: Any,
) -> bool:
    """Apply the accepted read boundary to a proposal's accepted base page."""

    try:
        brain_reads._visible_page(context, slug=page.slug, using=using, now=now)
    except KnowledgeNotFound:
        return False
    return True


def _materialize(
    context: KnowledgeRequestContext,
    candidate: _Candidate,
    page: BrainPage,
    *,
    accepted_base_visible: bool,
) -> ProposalCandidate:
    """Build the canonical preview for one in-lens candidate, or a bare row.

    A preview that cannot be completed is represented by an empty title: the
    proposal still exists (so the result cannot be ``none``), but nothing about
    it is disclosed.
    """

    try:
        locked = brain_review._lock_proposal(
            context,
            page_id=candidate.page_id,
            claim_id=candidate.claim_id,
            edit_id=candidate.edit_id,
            with_claims=None,
        )
        preview = _build_preview(context, locked, None)
    except (KnowledgeServiceError, brain_review.BrainReviewConflict):
        return ProposalCandidate(
            kind=candidate.kind,
            page_type=page.page_type,
            folder=page.folder,
            source_refs=frozenset(),
            accepted_base_visible=accepted_base_visible,
            order=candidate.page_slug,
        )
    proposed = preview["proposed"]
    return ProposalCandidate(
        kind=candidate.kind,
        page_type=str(proposed.get("page_type") or page.page_type),
        title=str(proposed.get("title") or ""),
        folder=page.folder,
        source_refs=frozenset(),
        pending_claim_count=len(locked.selected),
        accepted_base_visible=accepted_base_visible,
        order=candidate.page_slug,
    )


def proposal_existence(
    context: KnowledgeRequestContext,
    *,
    topic: str = "",
    page_slug: str = "",
    profile_ref: str,
) -> ProposalExistence:
    """Whether a lens-visible unaccepted proposal exists for this subject.

    ``topic`` is a free-text subject; ``page_slug`` addresses one page exactly.
    At least one is required. The Context Profile lens is mandatory and is
    resolved from the caller's own organization, never accepted from request
    JSON. A caller without a resolvable lens receives ``not_visible`` when any
    proposal exists, so it still cannot answer "nothing on this".
    """

    _validate_context(context, write=False)
    topic = " ".join(str(topic or "").split())
    page_slug = str(page_slug or "").strip()
    if not topic and not page_slug:
        raise KnowledgeServiceError("topic or page_slug must contain a non-whitespace value")
    if len(topic) > 200:
        raise KnowledgeServiceError("topic exceeds the 200-character limit")
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        candidates = _candidates(context)
        now = timezone.now()
        lens = _resolve_lens(context, profile_ref=profile_ref, using=alias)
        if not candidates:
            return {"schema_version": SCHEMA_VERSION, "status": "none"}
        page_ids = {candidate.page_id for candidate in candidates}
        pages = {
            page.id: page
            for page in BrainPage.objects.for_organization(context.organization_id).filter(
                id__in=page_ids
            )
        }
        source_by_page = _page_sources(context, page_ids)
        candidates = [
            candidate
            for candidate in candidates
            if candidate.page_id in pages
            and _topic_matches(candidate, pages[candidate.page_id], topic=topic, page_slug=page_slug)
        ]
        if not candidates:
            return {"schema_version": SCHEMA_VERSION, "status": "none"}
        if lens is None:
            return {"schema_version": SCHEMA_VERSION, "status": "not_visible"}
        materialized: list[ProposalCandidate] = []
        for candidate in sorted(candidates, key=lambda row: row.sort_key):
            page = pages[candidate.page_id]
            sources = frozenset(source_by_page.get(page.id, set()))
            if not _lens_admits(page.page_type, page.folder, sources, lens):
                continue
            accepted_base_visible = candidate.kind in ("page",) or _accepted_base_visible(
                context, page, using=alias, now=now
            )
            view = _materialize(
                context,
                candidate,
                page,
                accepted_base_visible=accepted_base_visible,
            )
            materialized.append(
                ProposalCandidate(
                    kind=view.kind,
                    page_type=view.page_type,
                    title=view.title,
                    folder=view.folder,
                    source_refs=sources,
                    pending_claim_count=view.pending_claim_count,
                    accepted_base_visible=view.accepted_base_visible,
                    order=view.order,
                )
            )
        if not materialized:
            # Proposals exist for this subject, but none is inside the lens.
            # This must never collapse to ``none``: that is the exact "nothing
            # on this" answer this projection exists to prevent.
            return {"schema_version": SCHEMA_VERSION, "status": "not_visible"}
        return decide_proposal_existence(proposals=materialized, lens=lens)


__all__ = [
    "ACCEPTANCE_ROLE",
    "ACCEPTANCE_ROUTE",
    "MAX_SUMMARY_CHARS",
    "NoProposal",
    "NotVisible",
    "ProposalAcceptance",
    "ProposalCandidate",
    "ProposalExistence",
    "ProposedOnly",
    "decide_proposal_existence",
    "proposal_existence",
]
