"""Jev-powered triage for the knowledge review surfaces.

Triage LABELS and ORDERS the human review queue; it never decides. A supported
candidate stays in the queue (batched low-priority), an ambiguous one carries
per-field disagreement annotations, an unsupported one rises for attention as a
suspected compiler defect. Identity reviews get the same treatment: the suggested
route is an annotation, the decision endpoints are untouched. Re-triage appends a
new annotation; the latest one per subject wins.

Every run is bounded, org-scoped, and disabled cleanly (no-op) when the judgment
service or the org flag is off. Nothing here accepts, publishes, activates,
dismisses, or merges knowledge; admission and identity authority stay with the
registered authorities and human review (D26).
"""

from __future__ import annotations

import time
from typing import Any, Mapping, NamedTuple, Sequence

from django.db import transaction
from django.db.models import F
from tenancy.connection_manager import current_tenant_db_alias

from .judgment import (
    CLIENT,
    ChoiceQuestion,
    JudgmentClient,
    NoulQuestion,
    ScoreQuestion,
    SKIP_BAD_RESPONSE,
    judgment_cache_key,
)
from .judgment_health import log_judge_skip
from .judgment_policy import BAND_DECISIVE_DEFAULT
from .models import (
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRevision,
    KnowledgeCandidate,
    KnowledgeTriageAnnotation,
)
from .services import KnowledgeRequestContext, KnowledgeServiceError, WRITE_PERMISSION

TRIAGE_BATCH_LIMIT = 25
IDENTITY_REVIEW_BATCH_LIMIT = 25
FLAG = "knowledge_judgment_triage_enabled"
MAX_EVIDENCE_FIELDS = 4
MAX_IDENTITY_FIELDS = 6

# Conflict pre-screen (PRD Slice 2): peers and relation labels for the choice
# question asked about each same-subject accepted claim.
CONFLICT_MAX_PEERS = 5
CONFLICT_JOB = "candidate_conflict_screen"
PEER_SUPPORTS = "supports"
PEER_CONTRADICTS = "contradicts"
PEER_SAYS_NOTHING = "says_nothing"

SUPPORTED = "supported"
AMBIGUOUS = "ambiguous"
UNSUPPORTED = "unsupported"

PRIORITY_RANK = {UNSUPPORTED: 0, AMBIGUOUS: 1, SUPPORTED: 2}

_CANDIDATE_LEVELS = [
    (
        "The cited evidence does not substantiate the claim text; the claim looks "
        "mistaken, overstated, or compiled from the wrong evidence."
    ),
    (
        "The evidence is related but inconclusive: partial support, conflicting "
        "sources, or wording that could plausibly go either way."
    ),
    (
        "The cited evidence directly substantiates the claim text as written."
    ),
]

_IDENTITY_LEVELS = [
    "The two subject descriptions are different entities and must stay unlinked.",
    (
        "The two subject descriptions are closely related and may or may not be the "
        "same entity: a variant, renamed, or partially overlapping record."
    ),
    "The two subject descriptions are the same entity.",
]


def triage_enabled(context: KnowledgeRequestContext) -> bool:
    from users.models import Organization

    row = Organization.objects.filter(id=context.organization_id).first()
    if row is None:
        return False
    return (row.settings or {}).get(FLAG) is True


def _permission(context: KnowledgeRequestContext, write: bool) -> None:
    required = WRITE_PERMISSION if write else "organization_knowledge:read"
    if required not in tuple(context.permission_scope or ()):
        raise KnowledgeServiceError("missing permission for judgment triage")


def _client_for(client: JudgmentClient | None) -> JudgmentClient:
    return client or CLIENT


def _using() -> str:
    return current_tenant_db_alias()


# --- candidate triage -------------------------------------------------------


def pending_candidates(context: KnowledgeRequestContext, limit: int) -> list[KnowledgeCandidate]:
    from .views import _pending_candidate_queryset

    rows = (
        _pending_candidate_queryset(context)
        .select_related("source_revision", "source_revision__knowledge_object")
        .order_by("created_at", "id")[:limit]
    )
    return list(rows)


def _claim_text(payload: Mapping[str, Any]) -> str:
    for key in ("statement", "text", "value", "summary"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:800]
    return _json_safe(payload)[:800] if isinstance(payload, str) else str(payload)[:800]


def _json_safe(value: Any) -> Any:
    import json

    try:
        return json.dumps(value, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def _candidate_state(candidate: KnowledgeCandidate) -> dict[str, Any]:
    revision = candidate.source_revision
    payload = revision.payload if isinstance(revision.payload, dict) else {}
    evidence = payload.get("evidence")
    if not isinstance(evidence, list):
        evidence = []
    claim = candidate.payload.get("statement") if isinstance(candidate.payload, dict) else None
    bounded_evidence = [
        {
            "source_type": item.get("source_type"),
            "quote": str(item.get("quote") or "")[:600],
            "locator": item.get("locator"),
        }
        for item in evidence[:MAX_EVIDENCE_FIELDS]
        if isinstance(item, dict)
    ]
    return {
        "claim_type": candidate.claim_type,
        "claim_text": (claim if isinstance(claim, str) and claim.strip() else "")[:800],
        "subject": candidate.subject_ref,
        "evidence": bounded_evidence,
        "compiled_by": candidate.compiler_key,
    }


def _candidate_questions(evidence_count: int) -> dict[str, Any]:
    questions: dict[str, Any] = {
        "support": ScoreQuestion(
            instructions=(
                "Judge how well the cited evidence substantiates the claim text "
                "for this claim type."
            ),
            criteria=list(_CANDIDATE_LEVELS),
        )
    }
    for index in range(min(evidence_count, MAX_EVIDENCE_FIELDS)):
        questions[f"evidence_{index}_supports"] = NoulQuestion(
            instructions=(
                f"Does `evidence[{index}].quote` from its source substantiate the "
                "claim text?"
            ),
            criteria={
                "true": "The quote alone supports the claim as written.",
                "false": "The quote does not support the claim as written.",
            },
        )
    return questions


def _route_support(score_value: float) -> str:
    return [UNSUPPORTED, AMBIGUOUS, SUPPORTED][min(int(score_value + 0.5), 2)]


# --- candidate conflict pre-screen ------------------------------------------


class ConflictPeer(NamedTuple):
    """One authorized accepted claim offered to the conflict pre-screen."""

    projection_id: str
    claim_text: str


def conflict_peers(
    context: KnowledgeRequestContext, candidate: KnowledgeCandidate
) -> list[ConflictPeer]:
    """Accepted claims with the same subject and claim type the context may read.

    Peers come only from rows the read paths would already show this context:
    the shared ``_authorized_projections`` envelope (the access-grant rule plus
    the unavailable-revision exclusion) with the organization pinned, so a peer
    whose projection requires a grant the context lacks never reaches Jev. An
    exact ``subject_ref`` + ``claim_type`` filter is used instead of the Slice 1
    recall helper on purpose: the screen wants every same-subject same-type
    peer, and a relevance-ranked cut on claim wording could drop a contradicting
    peer that shares little vocabulary with the candidate.
    """
    from .identity_access import _authorized_projections
    from .lifecycle import _accepted_claim_text

    visible = _authorized_projections(context).filter(
        organization_id=context.organization_id,
        status=AcceptedKnowledgeProjection.Status.ACTIVE,
        subject_ref=candidate.subject_ref,
    )
    rows = (
        AcceptedKnowledgeRevision.objects.using(_using())
        .filter(
            organization_id=context.organization_id,
            claim_type=candidate.claim_type,
            projection__in=visible,
            id=F("projection__current_revision_id"),
        )
        .order_by("projection_id", "id")[:CONFLICT_MAX_PEERS]
    )
    return [
        ConflictPeer(
            projection_id=str(row.projection_id),
            claim_text=str(_accepted_claim_text(row.payload, claim_type=row.claim_type))[:800],
        )
        for row in rows
    ]


def conflict_pre_screen(
    context: KnowledgeRequestContext,
    *,
    claim_text: str,
    peers: Sequence[ConflictPeer],
    client: JudgmentClient,
) -> tuple[list[dict[str, Any]], str | None]:
    """Ask Jev how each peer claim relates to the candidate claim.

    One request per candidate: shared state ``{claim_text, peers[<=5]}``, one
    ``choice`` question per peer (``supports`` | ``contradicts`` |
    ``says_nothing``). Only a peer judged ``contradicts`` at or above the
    decisive band is a possible conflict. Any failure is a recorded skip
    (``okl.judge.skipped`` plus the run's ``conflict_skips`` count), never an
    exception: the caller keeps the annotation exactly as the support judgment
    wrote it. The screen never writes ``contradiction_refs`` or any accepted
    state, and never changes a candidate's status.
    """
    organization_id = str(context.organization_id)
    state = {
        "claim_text": claim_text,
        "peers": [
            {"projection_id": peer.projection_id, "claim_text": peer.claim_text} for peer in peers
        ],
    }
    questions = {
        f"peer_{index}_relation": ChoiceQuestion(
            instructions=(
                f"Does `peers[{index}].claim_text` agree with `claim_text` for "
                "the same subject, as claims of the same type?"
            ),
            criteria={
                PEER_SUPPORTS: "The peer claim states the same thing as the claim text.",
                PEER_CONTRADICTS: "The peer claim states the opposite of the claim text.",
                PEER_SAYS_NOTHING: (
                    "The peer claim is about the same subject but neither agrees "
                    "with nor contradicts the claim text."
                ),
            },
        )
        for index in range(len(peers))
    }
    decision = client.decide_with_status(
        organization_id=organization_id,
        state=state,
        questions=questions,
    )
    if not decision.ok:
        log_judge_skip(
            organization_id=organization_id, job=CONFLICT_JOB, reason_code=decision.status
        )
        return [], decision.skip_reason
    conflicts: list[dict[str, Any]] = []
    valid_answers = 0
    for index, peer in enumerate(peers):
        answer = decision.response.answers.get(f"peer_{index}_relation")
        if answer is None or getattr(answer, "type", None) != "choice":
            continue
        valid_answers += 1
        probability = round(
            min(1.0, max(0.0, float(answer.probabilities.get(PEER_CONTRADICTS, 0.0)))), 3
        )
        if probability >= BAND_DECISIVE_DEFAULT:
            conflicts.append({"projection_id": peer.projection_id, "probability": probability})
    if not valid_answers:
        # The response parsed but no peer answer is a choice: record a skip
        # instead of a silent green screen with zero conflicts.
        log_judge_skip(
            organization_id=organization_id, job=CONFLICT_JOB, reason_code=SKIP_BAD_RESPONSE
        )
        return [], SKIP_BAD_RESPONSE
    return conflicts, None


def triage_candidates(
    context: KnowledgeRequestContext,
    *,
    limit: int = TRIAGE_BATCH_LIMIT,
    client: JudgmentClient | None = None,
) -> dict[str, Any]:
    """Append triage annotations for a bounded batch of pending candidates.

    The queue is never mutated: no candidate is accepted, rejected, or removed.
    """
    _permission(context, write=True)
    if not triage_enabled(context):
        return {"status": "disabled", "triaged": 0, "activates_knowledge": False}
    resolved = _client_for(client)
    if resolved.availability(str(context.organization_id)) != "available":
        return {
            "status": "judgment_unavailable",
            "triaged": 0,
            "activates_knowledge": False,
        }

    candidates = pending_candidates(context, min(max(1, limit), TRIAGE_BATCH_LIMIT))
    triaged = 0
    counts = {UNSUPPORTED: 0, AMBIGUOUS: 0, SUPPORTED: 0}
    conflict_screened = 0
    conflict_skips = 0
    started = time.monotonic()
    annotations: list[KnowledgeTriageAnnotation] = []
    for candidate in candidates:
        state = _candidate_state(candidate)
        questions = _candidate_questions(len(state["evidence"]))
        response = resolved.decide(
            organization_id=str(context.organization_id),
            state=state,
            questions=questions,
        )
        if response is None:
            continue
        support = response.answers.get("support")
        if support is None or getattr(support, "type", None) != "score":
            continue
        label = _route_support(support.score)
        field_nouls = {
            key: answer.noul
            for key, answer in response.answers.items()
            if key.startswith("evidence_") and getattr(answer, "type", None) == "noul"
        }
        detail = {
            "support_score": support.score,
            "support_probabilities": dict(support.probabilities),
            "confidence": support.confidence,
            "field_nouls": field_nouls,
            "legend": dict(support.legend),
        }
        priority_rank = PRIORITY_RANK[label]
        peers = conflict_peers(context, candidate)
        if peers:
            conflict_screened += 1
            conflicts, skip_reason = conflict_pre_screen(
                context,
                claim_text=str(state["claim_text"]),
                peers=peers,
                client=resolved,
            )
            if skip_reason is not None:
                conflict_skips += 1
            if conflicts:
                # A decisive contradiction rises for review no matter how well
                # the evidence supports the wording: cap the batched-low rank.
                detail["possible_conflicts"] = conflicts
                priority_rank = min(priority_rank, 1)
        annotations.append(
            KnowledgeTriageAnnotation(
                organization_id=context.organization_id,
                candidate=candidate,
                subject_kind="candidate",
                subject_key=str(candidate.id),
                label=label,
                priority_rank=priority_rank,
                detail=detail,
                judgment_receipt={
                    "model": response.model,
                    "request_hash": judgment_cache_key(state, questions),
                    "input_tokens": response.input_tokens,
                    "output_tokens": response.output_tokens,
                    "purpose": "candidate_review_triage",
                },
            )
        )
        counts[label] += 1
        triaged += 1

    if annotations:
        with transaction.atomic(using=_using()):
            KnowledgeTriageAnnotation.objects.using(_using()).bulk_create(annotations)

    return {
        "status": "triaged",
        "triaged": triaged,
        "scanned": len(candidates),
        "counts": counts,
        "conflict_screened": conflict_screened,
        "conflict_skips": conflict_skips,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "activates_knowledge": False,
    }


def latest_candidate_labels(
    context: KnowledgeRequestContext, candidate_ids: list[Any]
) -> dict[str, KnowledgeTriageAnnotation]:
    if not candidate_ids:
        return {}
    rows = (
        KnowledgeTriageAnnotation.objects.using(_using())
        .filter(
            organization_id=context.organization_id,
            subject_kind="candidate",
            candidate_id__in=list(candidate_ids),
        )
        .order_by("candidate_id", "created_at", "id")
    )
    latest: dict[str, KnowledgeTriageAnnotation] = {}
    for row in rows:
        latest[str(row.candidate_id)] = row
    return latest


# --- identity review routing ------------------------------------------------


def identity_review_rows(context: KnowledgeRequestContext, limit: int) -> list[dict[str, Any]]:
    from .views import _identity_review_page

    page = _identity_review_page(
        context,
        page_size=min(max(1, limit), IDENTITY_REVIEW_BATCH_LIMIT),
        cursor="",
    )
    return list(page.get("reviews") or [])


def route_identity_reviews(
    context: KnowledgeRequestContext,
    *,
    limit: int = IDENTITY_REVIEW_BATCH_LIMIT,
    client: JudgmentClient | None = None,
) -> dict[str, Any]:
    """Append routing annotations for a bounded batch of identity reviews.

    Merge and split stay governed operations: this only annotates and orders the
    review list; the decision endpoints and their authority checks are untouched.
    """
    _permission(context, write=True)
    if not triage_enabled(context):
        return {"status": "disabled", "routed": 0, "activates_knowledge": False}
    resolved = _client_for(client)
    if resolved.availability(str(context.organization_id)) != "available":
        return {
            "status": "judgment_unavailable",
            "routed": 0,
            "activates_knowledge": False,
        }

    reviews = identity_review_rows(context, min(max(1, limit), IDENTITY_REVIEW_BATCH_LIMIT))
    annotations: list[KnowledgeTriageAnnotation] = []
    routed = 0
    for review in reviews:
        identities = review.get("identities")
        if not isinstance(identities, list) or len(identities) < 2:
            continue
        subjects = [
            {
                "display_name": row.get("display_name"),
                "object_type": row.get("object_type"),
                "identifiers": row.get("identifiers"),
            }
            for row in identities[:2]
            if isinstance(row, Mapping)
        ]
        questions: dict[str, Any] = {
            "linkage": ScoreQuestion(
                instructions=(
                    "Judge how the two subject descriptions relate as entities."
                ),
                criteria=list(_IDENTITY_LEVELS),
            )
        }
        for index, subject in enumerate(subjects):
            questions[f"subject_{index}_identifiers_agree"] = NoulQuestion(
                instructions=(
                    f"Do the identifying fields of `subjects[{index}]` agree with the "
                    "other subject's matching fields?"
                ),
                criteria={
                    "true": "The identifying fields state the same values.",
                    "false": "The identifying fields disagree or are missing.",
                },
            )
        state = {"review_id": str(review.get("id") or ""), "subjects": subjects}
        response = resolved.decide(
            organization_id=str(context.organization_id),
            state=state,
            questions=questions,
        )
        if response is None:
            continue
        linkage = response.answers.get("linkage")
        if linkage is None or getattr(linkage, "type", None) != "score":
            continue
        route_label = ["unlinked", "review_required", "merge_suggested"][
            min(int(linkage.score + 0.5), 2)
        ]
        field_nouls = {
            key: answer.noul
            for key, answer in response.answers.items()
            if key.startswith("subject_") and getattr(answer, "type", None) == "noul"
        }
        annotations.append(
            KnowledgeTriageAnnotation(
                organization_id=context.organization_id,
                candidate=None,
                subject_kind="identity_review",
                subject_key=str(review.get("id") or ""),
                label=route_label,
                priority_rank=0 if route_label == "merge_suggested" else 1,
                detail={
                    "linkage_score": linkage.score,
                    "linkage_probabilities": dict(linkage.probabilities),
                    "confidence": linkage.confidence,
                    "field_nouls": field_nouls,
                    "legend": dict(linkage.legend),
                },
                judgment_receipt={
                    "model": response.model,
                    "request_hash": judgment_cache_key(state, questions),
                    "input_tokens": response.input_tokens,
                    "output_tokens": response.output_tokens,
                    "purpose": "identity_review_routing",
                },
            )
        )
        routed += 1

    if annotations:
        with transaction.atomic(using=_using()):
            KnowledgeTriageAnnotation.objects.using(_using()).bulk_create(annotations)

    return {
        "status": "routed",
        "routed": routed,
        "scanned": len(reviews),
        "activates_knowledge": False,
    }


def latest_identity_labels(context: KnowledgeRequestContext) -> dict[str, KnowledgeTriageAnnotation]:
    rows = (
        KnowledgeTriageAnnotation.objects.using(_using())
        .filter(
            organization_id=context.organization_id,
            subject_kind="identity_review",
        )
        .order_by("subject_key", "created_at", "id")
    )
    latest: dict[str, KnowledgeTriageAnnotation] = {}
    for row in rows:
        latest[row.subject_key] = row
    return latest
