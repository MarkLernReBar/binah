"""Pure typed construction of complete native Brain proposal previews.

The review domain supplies fully materialized, authorized and locked rows. This
module performs no database access and owns no acceptance or authorization path.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from difflib import unified_diff
from typing import Literal, NotRequired, TypedDict, cast
from uuid import UUID

from django.utils import timezone
from django.utils.crypto import salted_hmac
from users.access_roles import normalize_platform_role

from .brain_edit_content import SourceState, SourceStatePayload, source_state, source_reason
from .business_pages import BusinessMetadataPayload, metadata_payload
from .models import BrainClaim, BrainPage, BrainPageEdit, BrainPageRevision
from .services import KnowledgeRequestContext, KnowledgeServiceError, _canonical_json

PageType = Literal[
    "index",
    "company",
    "segment",
    "account",
    "person",
    "concept",
    "fact",
    "play",
    "outcome",
    "source",
    "agent",
]
Confidence = Literal["", "high", "medium", "low"]
AuthorKind = Literal["agent", "member", "system"]


class ClaimSnapshot(TypedDict):
    claim_id: str
    text: str
    source_ref: str
    observed_at: str
    confidence: Confidence


class PageSnapshot(TypedDict):
    page_type: PageType
    title: str
    body: str
    as_of: str
    claims: list[ClaimSnapshot]
    source_state: SourceStatePayload | None
    business_metadata: BusinessMetadataPayload | None


class PreviewTarget(TypedDict):
    kind: Literal["page", "claim", "edit"]
    page_id: str
    page_slug: str
    proposal_id: str
    with_claims: bool | None


class AbsentBase(TypedDict):
    kind: Literal["absent"]
    version: Literal[0]
    revision_id: None
    content: None


class RevisionBase(TypedDict):
    kind: Literal["revision"]
    version: int
    revision_id: str
    content: PageSnapshot


class PreviewProposer(TypedDict):
    actor_ref: str | None
    kind: AuthorKind | None
    proposed_at: str


class PreviewContent(TypedDict):
    schema_version: Literal["brain-proposal-preview.v1", "brain-proposal-preview.v2"]
    target: PreviewTarget
    proposer: PreviewProposer
    reason: str | None
    base: AbsentBase | RevisionBase
    proposed: PageSnapshot
    deferred_claims: list[ClaimSnapshot]


class PreviewDiff(TypedDict):
    title_changed: bool
    body_changed: bool
    title_unified: str
    body_unified: str
    claims_added: list[str]
    claims_removed: list[str]


class BrainProposalPreview(PreviewContent):
    complete: Literal[True]
    diff: PreviewDiff
    preview_token: str


class PageState(TypedDict):
    status: str
    source_projection_id: None
    updated_at: str


class EditState(TypedDict):
    id: str
    status: str
    base_version: int
    proposed_by: str
    updated_at: str


class ChildState(TypedDict):
    id: str
    page_id: str
    status: str
    source_revision_id: None
    updated_at: str
    pending: bool
    decided: bool


class PreviewManifest(PreviewContent):
    organization_id: str
    actor_id: str
    reviewer_role: str
    access_grants: list[str]
    page_state: PageState
    edit_state: EditState | None
    child_states: list[ChildState]


class AcceptResult(TypedDict):
    page_id: str
    revision_version: int
    accepted_claims: list[str]
    edit_id: NotRequired[str]


@dataclass(frozen=True)
class LockedProposal:
    page: BrainPage
    children: list[BrainClaim]
    selected: list[BrainClaim]
    edit: BrainPageEdit | None
    kind: Literal["page", "claim", "edit"]
    with_claims: bool | None
    decided: frozenset[UUID]
    base: BrainPageRevision | None


PREVIEW_REQUIRED = "A complete proposal preview is required before acceptance."
PREVIEW_CONFLICT = (
    "This proposal changed or its preview is incomplete. Reload the preview before accepting."
)


class BrainReviewConflict(KnowledgeServiceError):
    """The proposal was already decided, or is not in a state that can be."""


def _unified_diff(before: str, after: str) -> str:
    records = unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile="base",
        tofile="proposed",
    )
    return "".join(
        record if record.endswith("\n") else record + "\n\\ No newline at end of file\n"
        for record in records
    )


def _preview_text(value: object, *, nonempty: bool = False) -> str:
    if not isinstance(value, str) or (nonempty and not value.strip()):
        raise BrainReviewConflict(PREVIEW_CONFLICT)
    return value


def _preview_datetime(value: object) -> str:
    if not isinstance(value, datetime) or timezone.is_naive(value):
        raise BrainReviewConflict(PREVIEW_CONFLICT)
    return value.isoformat()


def _claim_snapshot(claim: BrainClaim) -> ClaimSnapshot:
    if claim.confidence not in BrainClaim.Confidence.values:
        raise BrainReviewConflict(PREVIEW_CONFLICT)
    return {
        "claim_id": str(claim.id),
        "text": _preview_text(claim.text, nonempty=True),
        "source_ref": _preview_text(claim.source_ref, nonempty=True),
        "observed_at": _preview_datetime(claim.observed_at),
        "confidence": cast(Confidence, claim.confidence),
    }


def _page_snapshot(
    page: BrainPage | BrainPageRevision, claims: list[ClaimSnapshot]
) -> PageSnapshot:
    if page.page_type not in BrainPage.PageType.values:
        raise BrainReviewConflict(PREVIEW_CONFLICT)
    return {
        "page_type": cast(PageType, page.page_type),
        "title": _preview_text(page.title, nonempty=True),
        "body": _preview_text(page.body),
        "as_of": _preview_datetime(page.as_of),
        "claims": claims,
        "business_metadata": metadata_payload(page.business_metadata),
        "source_state": (source_state(page).model_dump(mode="json") if isinstance(page, BrainPage)
                         else page.source_state),
    }


def _frozen_claims(value: object) -> list[ClaimSnapshot]:
    if not isinstance(value, list):
        raise BrainReviewConflict(PREVIEW_CONFLICT)
    result: list[ClaimSnapshot] = []
    identities: set[str] = set()
    for raw in value:
        if not isinstance(raw, dict):
            raise BrainReviewConflict(PREVIEW_CONFLICT)
        try:
            identity = str(UUID(_preview_text(raw.get("id"), nonempty=True)))
            observed = datetime.fromisoformat(_preview_text(raw.get("observed_at")))
        except ValueError as exc:
            raise BrainReviewConflict(PREVIEW_CONFLICT) from exc
        confidence = raw.get("confidence")
        if identity in identities or confidence not in BrainClaim.Confidence.values:
            raise BrainReviewConflict(PREVIEW_CONFLICT)
        identities.add(identity)
        result.append(
            {
                "claim_id": identity,
                "text": _preview_text(raw.get("text"), nonempty=True),
                "source_ref": _preview_text(raw.get("source_ref"), nonempty=True),
                "observed_at": _preview_datetime(observed),
                "confidence": cast(Confidence, confidence),
            }
        )
    return sorted(result, key=lambda c: (datetime.fromisoformat(c["observed_at"]), c["claim_id"]))


def _build_preview(
    context: KnowledgeRequestContext,
    locked: LockedProposal,
    reviewer_role: str | None,
) -> BrainProposalPreview:
    page, edit = locked.page, locked.edit
    latest = locked.base
    rows = [page, *locked.children]
    if edit is not None:
        rows.append(edit)
    if latest is not None:
        rows.append(latest)
    if any(row.get_deferred_fields() for row in rows):
        raise BrainReviewConflict(PREVIEW_CONFLICT)
    if page.source_projection_id is not None or any(
        c.source_revision_id is not None for c in locked.children
    ):
        raise BrainReviewConflict(PREVIEW_CONFLICT)
    accepted = sorted(
        (c for c in locked.children if c.status == BrainClaim.Status.ACCEPTED),
        key=lambda c: (c.observed_at, str(c.id)),
    )
    accepted_snapshots = [_claim_snapshot(c) for c in accepted]
    base: AbsentBase | RevisionBase
    if locked.kind == "page":
        if latest is not None or accepted:
            raise BrainReviewConflict(PREVIEW_CONFLICT)
        base = {"kind": "absent", "version": 0, "revision_id": None, "content": None}
    else:
        if latest is None:
            raise BrainReviewConflict(PREVIEW_CONFLICT)
        frozen = _page_snapshot(latest, _frozen_claims(latest.claims))
        current = _page_snapshot(page, accepted_snapshots)
        if latest.source_state is None:
            current["source_state"] = None
        if frozen != current:
            raise BrainReviewConflict(PREVIEW_CONFLICT)
        base = {
            "kind": "revision",
            "version": latest.version,
            "revision_id": str(latest.id),
            "content": frozen,
        }
    selected = sorted(locked.selected, key=lambda c: (c.observed_at, str(c.id)))
    proposed_claims = sorted(
        accepted + (selected if locked.with_claims is not False else []),
        key=lambda c: (c.observed_at, str(c.id)),
    )
    proposed = _page_snapshot(page, [_claim_snapshot(c) for c in proposed_claims])
    reason = None
    proposer: PreviewProposer
    if edit is not None:
        proposed["title"] = _preview_text(edit.title, nonempty=True)
        proposed["body"] = _preview_text(edit.body)
        reason = _preview_text(edit.reason, nonempty=True)
        if edit.base_source_state is not None and edit.base_source_state != source_state(page).model_dump(mode="json"):
            raise BrainReviewConflict(PREVIEW_CONFLICT)
        if edit.proposed_source_state is not None:
            old = SourceState.model_validate(edit.base_source_state)
            new = SourceState.model_validate(edit.proposed_source_state)
            if reason != source_reason(old, new):
                raise BrainReviewConflict(PREVIEW_CONFLICT)
            proposed["source_state"] = new.model_dump(mode="json")
            proposed["as_of"] = new.as_of.isoformat()
        proposer = {
            "actor_ref": _preview_text(edit.proposed_by, nonempty=True),
            "kind": None,
            "proposed_at": _preview_datetime(edit.created_at),
        }
    elif locked.kind == "claim":
        proposer = {
            "actor_ref": None,
            "kind": None,
            "proposed_at": _preview_datetime(selected[0].created_at),
        }
    else:
        if page.author_kind not in BrainPage.AuthorKind.values:
            raise BrainReviewConflict(PREVIEW_CONFLICT)
        proposer = {
            "actor_ref": page.author_ref or None,
            "kind": cast(AuthorKind, page.author_kind),
            "proposed_at": _preview_datetime(page.created_at),
        }
    content: PreviewContent = {
        "schema_version": "brain-proposal-preview.v2" if page.business_metadata is not None else "brain-proposal-preview.v1",
        "target": {
            "kind": locked.kind,
            "page_id": str(page.id),
            "page_slug": page.slug,
            "proposal_id": str(
                edit.id if edit else selected[0].id if locked.kind == "claim" else page.id
            ),
            "with_claims": locked.with_claims,
        },
        "proposer": proposer,
        "reason": reason,
        "base": base,
        "proposed": proposed,
        "deferred_claims": (
            [_claim_snapshot(c) for c in selected] if locked.with_claims is False else []
        ),
    }
    relevant = sorted(accepted + selected, key=lambda c: str(c.id))
    manifest: PreviewManifest = {
        **content,
        "organization_id": str(context.organization_id),
        "actor_id": context.actor_id,
        "reviewer_role": normalize_platform_role(reviewer_role),
        "access_grants": sorted(context.access_grants),
        "page_state": {
            "status": page.status,
            "source_projection_id": None,
            "updated_at": _preview_datetime(page.updated_at),
        },
        "edit_state": (
            {
                "id": str(edit.id),
                "status": edit.status,
                "base_version": edit.base_version,
                "proposed_by": edit.proposed_by,
                "updated_at": _preview_datetime(edit.updated_at),
            }
            if edit
            else None
        ),
        "child_states": [
            {
                "id": str(c.id),
                "page_id": str(c.page_id),
                "status": c.status,
                "source_revision_id": None,
                "updated_at": _preview_datetime(c.updated_at),
                "pending": c.status == BrainClaim.Status.PROPOSED,
                "decided": c.id in locked.decided,
            }
            for c in relevant
        ],
    }
    before = base["content"]
    before_title, before_body = (before["title"], before["body"]) if before else ("", "")
    old_ids = [c["claim_id"] for c in before["claims"]] if before else []
    new_ids = [c["claim_id"] for c in proposed["claims"]]
    diff: PreviewDiff = {
        "title_changed": before_title != proposed["title"],
        "body_changed": before_body != proposed["body"],
        "title_unified": _unified_diff(before_title, proposed["title"]),
        "body_unified": _unified_diff(before_body, proposed["body"]),
        "claims_added": [identity for identity in new_ids if identity not in old_ids],
        "claims_removed": [identity for identity in old_ids if identity not in new_ids],
    }
    return {
        **content,
        "complete": True,
        "diff": diff,
        "preview_token": "bp1:"
        + salted_hmac(
            "organization_knowledge.brain_preview.v1",
            _canonical_json(manifest),
            algorithm="sha256",
        ).hexdigest(),
    }
