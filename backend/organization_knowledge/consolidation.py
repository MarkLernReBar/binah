"""Nightly review: bounded per-organization consolidation PROPOSALS.

The job reads accepted state and usage receipts and writes suggestions --
"retire", "merge", "refresh" -- plus a rebuildable usage rollup. It never
changes accepted knowledge: execution stays with the existing retraction and
supersession paths behind a human or registered-authority receipt, recorded as
a ``KnowledgeMaintenanceDecision``. Nothing is hard-deleted.

Bounded by module constants, each with a test: at most
:data:`MAX_CLAIMS_PER_NIGHT` claims examined per organization per night
(oldest-unread first, remainder carried to the next night through the previous
run's receipt), at most :data:`USAGE_RECEIPT_LIMIT` receipts rolled up, and at
most :data:`MAX_PAIR_QUESTIONS_PER_NIGHT` Jev pair questions. Decay is code,
not judgment: retire and refresh are deterministic rules; Jev answers only the
``duplicate_of`` question through the existing client's ``decide()``. A Jev
failure (``None``) yields no merge proposal for that pair plus a recorded skip
and a deduplicated per-organization alert -- never a guess, and never a failed
run. The alert is resolved by the next run that completes without a Jev
outage.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Mapping

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from celery import shared_task

from command_center.alert_event_store import (
    alert_error_severity,
    resolve_deduplicated_alert_event,
    upsert_deduplicated_alert_event,
)
from task_outbox.celery import SegmentedTaskOutboxTask
from task_outbox.contracts import WorkLane
from tenancy.connection_manager import current_tenant_db_alias

from .judgment import CLIENT, JudgmentClient, NoulQuestion, judgment_cache_key
from .lifecycle import _accepted_claim_text, _existing_replay, _record_result, _with_receipt
from .models import (
    AcceptedKnowledgeInvalidation,
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRevision,
    KnowledgeAccessReceipt,
    KnowledgeClaimUsageRollup,
    KnowledgeMaintenanceProposal,
)
from .services import (
    WRITE_PERMISSION,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _parse_observed_at,
    _request_hash,
    _validate_context,
)

#: Registered TaskOutbox task name; the schedule family points here.
CONSOLIDATION_TASK_NAME = "organization_knowledge.run_consolidation_for_organization"

#: The lifecycle receipt operation this job records (not an access-bound read).
CONSOLIDATION_OPERATION = "consolidate"

#: Per-organization kill switch in ``Organization.settings``; default off.
FLAG = "knowledge_consolidation_enabled"

#: The two nightly jobs the shared leaf runs. Each has its own schedule family, and the
#: family's payload names the job. The consolidation payload omits ``job``, so it takes
#: the default and an already-queued message behaves exactly as before.
CONSOLIDATION_JOB = "consolidation"
DREAMING_JOB = "dreaming"
NIGHTLY_JOBS = frozenset({CONSOLIDATION_JOB, DREAMING_JOB})

#: One deduplicated Command Center alert per organization, resolved by the next
#: clean run, exactly like the graph snapshot's alert.
ALERT_DEDUPE_KEY = "organization-knowledge-consolidation"

#: Claims examined per organization per night. The remainder is carried to the
#: next night through this run's receipt, never dropped.
MAX_CLAIMS_PER_NIGHT = 200

#: "Not read in N days" window for the retire rule.
NOT_READ_DAYS = 90

#: A claim must be at least this old before usage-based decay may propose
#: retiring it, so a newly accepted claim is never proposed for retirement just
#: for being new. 180 days is six times the wiki's 30-day staleness window and
#: comfortably longer than a business quarter.
RETIRE_MIN_AGE_DAYS = 180

#: Receipt window the nightly rollup reads: the last two days of receipts.
USAGE_RECEIPT_WINDOW_DAYS = 2

#: Hard ceiling on receipts scanned per run so one noisy tenant cannot make
#: the rollup unbounded; truncation is recorded in the run receipt.
USAGE_RECEIPT_LIMIT = 5_000

#: Receipt operations whose result payloads already carry claim or projection
#: ids. Only these are rolled up; nothing is edited to add ids. ``wiki_page``
#: receipts name each claim on the rendered page by revision id, and reading a
#: page is reading every claim it shows, so those count too.
ROLLUP_OPERATIONS = (
    "resolve",
    "browse_accepted",
    "browse_accepted_page",
    "operational_context",
    "evidence",
    "wiki_page",
)

#: Same-subject, same-claim-type peers asked per examined claim.
DUPLICATE_PEERS = 3

#: A noul at or above this probability proposes a merge; below it the answer is
#: recorded in the batch receipt fields only.
DUPLICATE_DECISIVE = 0.90

#: Pair questions per night. 240 questions in 16-question batches is 15 decide()
#: calls, which fits the client's 30-token per-org bucket with margin.
MAX_PAIR_QUESTIONS_PER_NIGHT = 240

#: The client's own per-request question bound.
PAIR_BATCH_QUESTIONS = 16

#: Claim text carried into a Jev state, per side of a pair.
PAIR_TEXT_CHARS = 400

#: Skip entries kept verbatim in the run receipt; the total count is always kept.
SKIP_RECORD_LIMIT = 100

#: Rationale length bound.
RATIONALE_MAX_CHARS = 1_000


@dataclass(frozen=True, slots=True)
class _ClaimRead:
    """One claim id a read receipt named, with its projection when carried."""

    claim_id: uuid.UUID
    projection_id: uuid.UUID | None


@dataclass(frozen=True, slots=True)
class _CandidateClaim:
    """One eligible accepted claim, as a light ordering row."""

    revision_id: uuid.UUID
    projection_id: uuid.UUID
    subject_ref: str
    object_type: str
    claim_type: str
    as_of: datetime


@dataclass(frozen=True, slots=True)
class _ExaminedClaim:
    """One examined claim with the text the deterministic rules and Jev see."""

    candidate: _CandidateClaim
    valid_until: datetime | None
    text: str


@dataclass(frozen=True, slots=True)
class _PairQuestion:
    """One duplicate_of question over an examined claim and one peer."""

    examined: _ExaminedClaim
    peer: _CandidateClaim
    peer_text: str


@dataclass(frozen=True, slots=True)
class _Proposed:
    """One proposal this run will append, before it is persisted."""

    kind: str
    target_projection_id: uuid.UUID
    target_revision_id: uuid.UUID
    merge_into_revision_id: uuid.UUID | None
    rationale: str
    judgment_receipt: dict[str, Any]


def consolidation_enabled(context: KnowledgeRequestContext) -> bool:
    from users.models import Organization

    row = (
        Organization.objects.using(current_tenant_db_alias())
        .filter(id=context.organization_id)
        .first()
    )
    if row is None:
        return False
    return nightly_review_enabled(row)


def nightly_review_enabled(organization: Any) -> bool:
    """The one switch the nightly families read, from an already-loaded organization.

    ``FLAG`` admits both nightly jobs: the Nightly review and dreaming. The switch is
    absent (OFF) until an administrator turns it on, so a workspace with no explicit
    decision runs nothing overnight.
    """

    return isinstance(organization.settings, Mapping) and organization.settings.get(FLAG) is True


def set_nightly_review_enabled(
    organization: Any, *, enabled: bool, using: str | None = None
) -> bool:
    """Persist the nightly switch for one organization and return what was stored.

    The row is re-read under a row lock and only the one key is written, so two
    administrators changing different settings at once do not clobber each other's
    keys and the caller's in-memory blob is never trusted as the base.
    """

    from users.models import Organization

    alias = using or current_tenant_db_alias()
    with transaction.atomic(using=alias):
        row = (
            Organization.objects.using(alias)
            .select_for_update()
            .filter(id=organization.pk)
            .first()
        )
        if row is None:
            raise KnowledgeServiceError("the organization no longer exists")
        merged = dict(row.settings or {})
        merged[FLAG] = bool(enabled)
        row.settings = merged
        row.save(using=alias, update_fields=["settings", "updated_at"])
    return bool(enabled)


def _using() -> str:
    return current_tenant_db_alias()


# --- usage rollup ------------------------------------------------------------


def _receipt_claim_reads(payload: Mapping[str, Any]) -> tuple[list[_ClaimRead], int]:
    """Extract the claim ids one read receipt already carries.

    ``resolve`` / ``browse_accepted`` / ``browse_accepted_page`` receipts list
    ``claims[*].claim_id`` and ``claims[*].projection_id``. An
    ``operational_context`` receipt lists ``claims[*].claim_id`` and carries
    projection ids under ``selection.included[*]``; the two are joined by
    claim id. An ``evidence`` receipt names one claim id. Entries that do not
    carry a usable id are counted and skipped, never guessed.
    """

    reads: list[_ClaimRead] = []
    skipped = 0
    claims = payload.get("claims") if isinstance(payload, Mapping) else None
    if not isinstance(claims, list):
        claims = []
    projections_by_claim: dict[str, str] = {}
    selection = payload.get("selection") if isinstance(payload, Mapping) else None
    if isinstance(selection, Mapping):
        included = selection.get("included")
        if isinstance(included, list):
            for entry in included:
                if not isinstance(entry, Mapping):
                    continue
                claim_id = entry.get("claim_id")
                projection_id = entry.get("projection_id")
                if isinstance(claim_id, str) and isinstance(projection_id, str):
                    projections_by_claim[claim_id] = projection_id
    for claim in claims:
        if not isinstance(claim, Mapping):
            skipped += 1
            continue
        claim_id = claim.get("claim_id", claim.get("revision_id"))
        projection_id = claim.get("projection_id", projections_by_claim.get(str(claim_id)))
        if not isinstance(claim_id, str):
            skipped += 1
            continue
        try:
            claim_uuid = uuid.UUID(claim_id)
            projection_uuid = uuid.UUID(projection_id) if isinstance(projection_id, str) else None
        except ValueError:
            skipped += 1
            continue
        reads.append(_ClaimRead(claim_id=claim_uuid, projection_id=projection_uuid))
    if isinstance(payload, Mapping) and isinstance(payload.get("claim_id"), str):
        try:
            reads.append(_ClaimRead(claim_id=uuid.UUID(payload["claim_id"]), projection_id=None))
        except ValueError:
            skipped += 1
    return reads, skipped


def _rebuild_usage_rollup(
    context: KnowledgeRequestContext,
    *,
    as_of: datetime,
    run_day: date,
    using: str,
) -> dict[str, Any]:
    """Replace this run's rollup partition from the last two days of receipts."""

    window_start = as_of - timedelta(days=USAGE_RECEIPT_WINDOW_DAYS)
    receipts = (
        KnowledgeAccessReceipt.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            operation__in=ROLLUP_OPERATIONS,
            status=KnowledgeAccessReceipt.Status.SUCCEEDED,
            created_at__gte=window_start,
            created_at__lt=as_of,
        )
        .order_by("-created_at", "-id")[: USAGE_RECEIPT_LIMIT + 1]
    )
    rows = list(receipts)
    truncated = len(rows) > USAGE_RECEIPT_LIMIT
    rows = rows[:USAGE_RECEIPT_LIMIT]

    per_claim: dict[uuid.UUID, dict[str, Any]] = {}
    unmapped_claims = 0
    skipped_entries = 0
    for receipt in rows:
        payload = receipt.result_payload
        if not isinstance(payload, Mapping):
            payload = {}
        reads, skipped = _receipt_claim_reads(payload)
        skipped_entries += skipped
        for read in reads:
            entry = per_claim.setdefault(
                read.claim_id, {"read_count": 0, "operations": {}, "projection_id": None}
            )
            entry["read_count"] += 1
            entry["operations"][receipt.operation] = (
                entry["operations"].get(receipt.operation, 0) + 1
            )
            if read.projection_id is not None:
                entry["projection_id"] = read.projection_id

    unresolved = sorted(
        claim_id for claim_id, entry in per_claim.items() if entry["projection_id"] is None
    )
    if unresolved:
        projection_by_claim = dict(
            AcceptedKnowledgeRevision.objects.using(using)
            .filter(
                organization_id=context.organization_id,
                id__in=unresolved,
            )
            .values_list("id", "projection_id")
        )
        for claim_id in unresolved:
            projection_id = projection_by_claim.get(claim_id)
            if projection_id is None:
                unmapped_claims += 1
            else:
                per_claim[claim_id]["projection_id"] = projection_id

    rollup_rows = [
        KnowledgeClaimUsageRollup(
            organization_id=context.organization_id,
            rollup_day=run_day,
            claim_id=claim_id,
            projection_id=entry["projection_id"],
            read_count=entry["read_count"],
            operations=dict(entry["operations"]),
        )
        for claim_id, entry in sorted(per_claim.items())
    ]
    with transaction.atomic(using=using):
        _bind_database_scope(context, using=using)
        KnowledgeClaimUsageRollup.objects.using(using).filter(
            organization_id=context.organization_id,
            rollup_day=run_day,
        ).delete()
        if rollup_rows:
            KnowledgeClaimUsageRollup.objects.using(using).bulk_create(rollup_rows, batch_size=500)
    return {
        "receipts": len(rows),
        "rows": len(rollup_rows),
        "truncated": truncated,
        "skipped_entries": skipped_entries,
        "unmapped_claims": unmapped_claims,
    }


# --- candidate claims --------------------------------------------------------


def _examinable_revisions(
    context: KnowledgeRequestContext, *, using: str
) -> tuple[list[_CandidateClaim], int]:
    """The claims this job may examine: unrestricted projections only.

    The Nightly review runs with no caller and holds no access grants, so it
    applies the same grant rule every read path applies, from the system
    side of it: a projection whose ``required_access_grants`` is non-empty is
    restricted knowledge and is never examined, never a peer, never a
    proposal target, and its text never leaves the tenant database. This
    helper is the only way the job selects claims, so every later step
    (decay rules, peer selection, refresh, retire) draws from the
    unrestricted set. Returns the examinable candidates and how many
    restricted projections were skipped -- a count only, no ids, no text.
    """

    invalidated = (
        AcceptedKnowledgeInvalidation.objects.using(using)
        .filter(organization_id=context.organization_id)
        .values("revision_id")
    )
    eligible = (
        AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            projection__status=AcceptedKnowledgeProjection.Status.ACTIVE,
            id=F("projection__current_revision_id"),
        )
        .exclude(id__in=invalidated)
    )
    restricted_count = eligible.exclude(projection__required_access_grants=[]).count()
    candidates = [
        _CandidateClaim(
            revision_id=row["id"],
            projection_id=row["projection_id"],
            subject_ref=row["projection__subject_ref"],
            object_type=row["projection__object_type"],
            claim_type=row["claim_type"],
            as_of=row["as_of"],
        )
        for row in (
            eligible.filter(projection__required_access_grants=[])
            .order_by("as_of", "id")
            .values(
                "id",
                "projection_id",
                "projection__subject_ref",
                "projection__object_type",
                "claim_type",
                "as_of",
            )
        )
    ]
    return candidates, restricted_count


def _previous_examined(
    context: KnowledgeRequestContext, *, as_of: datetime, using: str
) -> set[uuid.UUID]:
    """Claim ids the previous run examined, for carry-over ordering."""

    row = (
        KnowledgeAccessReceipt.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            operation=CONSOLIDATION_OPERATION,
            created_at__lt=as_of,
        )
        .order_by("-created_at", "-id")
        .first()
    )
    if row is None or not isinstance(row.result_payload, Mapping):
        return set()
    examined = row.result_payload.get("examined_revision_ids")
    if not isinstance(examined, list):
        return set()
    previous: set[uuid.UUID] = set()
    for value in examined:
        try:
            previous.add(uuid.UUID(str(value)))
        except ValueError:
            continue
    return previous


def _examine_order(
    candidates: list[_CandidateClaim],
    *,
    read_keys: set[uuid.UUID],
    previous: set[uuid.UUID],
) -> list[_CandidateClaim]:
    """Oldest-unread first, with the previous night's remainder carried ahead.

    Claims the previous run already examined sort after the ones it never
    reached, so a bound that leaves claims behind carries them to the front of
    the next night instead of re-examining the same head forever. Within each
    group, unread claims come before read ones, oldest ``as_of`` first.
    """

    def key(candidate: _CandidateClaim) -> tuple[int, int, Any, uuid.UUID]:
        carried = 1 if candidate.revision_id in previous else 0
        unread = 0 if candidate.revision_id not in read_keys else 1
        return (carried, unread, candidate.as_of, candidate.revision_id)

    return sorted(candidates, key=key)


def _read_keys(context: KnowledgeRequestContext, *, run_day: date, using: str) -> set[uuid.UUID]:
    """Claim and projection ids with a rollup row inside the not-read window."""

    cutoff = run_day - timedelta(days=NOT_READ_DAYS)
    rows = (
        KnowledgeClaimUsageRollup.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            rollup_day__gt=cutoff,
        )
        .values_list("claim_id", "projection_id")
    )
    keys: set[uuid.UUID] = set()
    for claim_id, projection_id in rows:
        keys.add(claim_id)
        if projection_id is not None:
            keys.add(projection_id)
    return keys


def _examined_claims(
    context: KnowledgeRequestContext,
    *,
    selected: list[_CandidateClaim],
    using: str,
) -> list[_ExaminedClaim]:
    revisions = {
        revision.id: revision
        for revision in AcceptedKnowledgeRevision.objects.using(using).filter(
            organization_id=context.organization_id,
            id__in=[candidate.revision_id for candidate in selected],
        )
    }
    examined: list[_ExaminedClaim] = []
    for candidate in selected:
        revision = revisions.get(candidate.revision_id)
        if revision is None:
            continue
        text = _accepted_claim_text(revision.payload, claim_type=revision.claim_type)
        examined.append(
            _ExaminedClaim(
                candidate=candidate,
                valid_until=revision.valid_until,
                text=str(text)[:PAIR_TEXT_CHARS],
            )
        )
    return examined


# --- deterministic rules (code, not Jev) ---------------------------------------


def _wiki_stale(claim: _ExaminedClaim) -> bool:
    """The wiki's own staleness rule, reused -- not forked.

    ``wiki._stale_claim_types`` decides staleness for the wiki surfaces with
    ``STALE_CLAIM_DAYS``; passing the single claim's own shape reuses that
    exact rule for one claim.
    """

    from .wiki import _stale_claim_types

    stale_types = _stale_claim_types(
        [
            {
                "claim_type": claim.candidate.claim_type,
                "as_of": claim.candidate.as_of.isoformat(),
            }
        ]
    )
    return claim.candidate.claim_type in stale_types


def _deterministic_proposals(
    claim: _ExaminedClaim,
    *,
    read_keys: set[uuid.UUID],
    as_of: datetime,
) -> _Proposed | None:
    """Retire and refresh are rules, so they are decided in code, not by Jev."""

    if claim.valid_until is not None and claim.valid_until < as_of:
        return _Proposed(
            kind=KnowledgeMaintenanceProposal.Kind.RETIRE,
            target_projection_id=claim.candidate.projection_id,
            target_revision_id=claim.candidate.revision_id,
            merge_into_revision_id=None,
            rationale=(
                "Suggested clean-up: this claim passed its valid-until date, so a "
                "reviewer should retire it through the governed path."
            ),
            judgment_receipt={"rule": "valid_until_passed"},
        )
    not_read = (
        claim.candidate.revision_id not in read_keys
        and claim.candidate.projection_id not in read_keys
    )
    if not_read and claim.candidate.as_of < as_of - timedelta(days=RETIRE_MIN_AGE_DAYS):
        return _Proposed(
            kind=KnowledgeMaintenanceProposal.Kind.RETIRE,
            target_projection_id=claim.candidate.projection_id,
            target_revision_id=claim.candidate.revision_id,
            merge_into_revision_id=None,
            rationale=(
                f"Suggested clean-up: not read in {NOT_READ_DAYS} days and older than "
                f"{RETIRE_MIN_AGE_DAYS} days, so a reviewer should decide whether to "
                "retire it through the governed path."
            ),
            judgment_receipt={
                "rule": "not_read_and_old",
                "not_read_days": NOT_READ_DAYS,
                "min_age_days": RETIRE_MIN_AGE_DAYS,
            },
        )
    if _wiki_stale(claim):
        return _Proposed(
            kind=KnowledgeMaintenanceProposal.Kind.REFRESH,
            target_projection_id=claim.candidate.projection_id,
            target_revision_id=claim.candidate.revision_id,
            merge_into_revision_id=None,
            rationale=(
                "Needs a fresh look: stale by the wiki's own staleness rule, so a "
                "reviewer should refresh or retire it through the governed path."
            ),
            judgment_receipt={"rule": "wiki_stale"},
        )
    return None


# --- Jev duplicate questions ---------------------------------------------------


def _pair_questions(
    examined: list[_ExaminedClaim],
    candidates: list[_CandidateClaim],
    *,
    decided: set[uuid.UUID],
    peer_texts: Mapping[uuid.UUID, str],
) -> tuple[list[_PairQuestion], int]:
    """One duplicate_of pair per (examined claim, top peers), oldest peers first.

    Only claims with no deterministic proposal this run are asked about, so a
    claim already proposed for retirement is not also proposed for merging.
    Each unordered pair is asked once, whichever side is examined. Returns the
    bounded question list and how many pairs the nightly cap dropped.
    """

    by_subject: dict[tuple[str, str], list[_CandidateClaim]] = {}
    for candidate in candidates:
        by_subject.setdefault((candidate.subject_ref, candidate.claim_type), []).append(candidate)
    questions: list[_PairQuestion] = []
    seen_pairs: set[tuple[uuid.UUID, uuid.UUID]] = set()
    dropped = 0
    for claim in examined:
        if claim.candidate.revision_id in decided:
            continue
        peers = [
            peer
            for peer in by_subject.get(
                (claim.candidate.subject_ref, claim.candidate.claim_type), []
            )
            if peer.projection_id != claim.candidate.projection_id
        ][:DUPLICATE_PEERS]
        for peer in peers:
            if (claim.candidate.revision_id, peer.revision_id) in seen_pairs or (
                peer.revision_id,
                claim.candidate.revision_id,
            ) in seen_pairs:
                continue
            seen_pairs.add((claim.candidate.revision_id, peer.revision_id))
            if len(questions) >= MAX_PAIR_QUESTIONS_PER_NIGHT:
                dropped += 1
                continue
            questions.append(
                _PairQuestion(
                    examined=claim,
                    peer=peer,
                    peer_text=str(peer_texts.get(peer.revision_id, ""))[:PAIR_TEXT_CHARS],
                )
            )
    return questions, dropped


def _pair_state(questions: list[_PairQuestion]) -> dict[str, Any]:
    return {
        "pairs": [
            {
                "source": {
                    "claim_type": question.examined.candidate.claim_type,
                    "subject": question.examined.candidate.subject_ref,
                    "text": question.examined.text,
                },
                "peer": {
                    "claim_type": question.peer.claim_type,
                    "subject": question.peer.subject_ref,
                    "text": question.peer_text,
                },
            }
            for question in questions
        ]
    }


def _pair_questions_spec(count: int) -> dict[str, NoulQuestion]:
    return {
        f"pair_{index}": NoulQuestion(
            instructions=(
                f"Does the source claim of `pairs[{index}]` duplicate its peer claim: "
                "the same fact about the same subject, so one should merge into the "
                "other?"
            ),
            criteria={
                "true": "The two claims state the same fact about the same subject.",
                "false": (
                    "The two claims differ in subject, fact, or scope and must stay " "separate."
                ),
            },
        )
        for index in range(count)
    }


def _ask_pairs(
    context: KnowledgeRequestContext,
    questions: list[_PairQuestion],
    *,
    client: JudgmentClient,
    pairs_dropped: int,
) -> tuple[list[_Proposed], list[dict[str, Any]], dict[str, Any]]:
    """Ask Jev duplicate_of nouls in bounded batches; None means a recorded skip.

    Jev is a signal, never the authority: a ``None`` response yields no merge
    proposal for that batch plus a skip record -- never a guess. A Jev outage
    sets ``degraded`` so the caller raises the per-org alert without failing.
    """

    proposals: list[_Proposed] = []
    skips: list[dict[str, Any]] = []
    calls = 0
    pairs_asked = 0
    duplicates_found = 0
    degraded = False
    degraded_reason: str | None = None
    availability = client.availability(str(context.organization_id))
    if availability != "available":
        for question in questions:
            skips.append(
                {
                    "claim_id": str(question.examined.candidate.revision_id),
                    "peer_claim_id": str(question.peer.revision_id),
                    "reason": availability,
                }
            )
        return (
            proposals,
            skips,
            {
                "status": "skipped",
                "skip_reason": availability,
                "calls": 0,
                "pairs_asked": 0,
                "pairs_capped": pairs_dropped,
                "duplicates_found": 0,
                "degraded": True,
            },
        )

    for start in range(0, len(questions), PAIR_BATCH_QUESTIONS):
        batch = questions[start : start + PAIR_BATCH_QUESTIONS]
        state = _pair_state(batch)
        spec = _pair_questions_spec(len(batch))
        response = client.decide(
            organization_id=str(context.organization_id),
            state=state,
            questions=spec,
        )
        calls += 1
        pairs_asked += len(batch)
        if response is None:
            degraded = True
            if degraded_reason is None:
                degraded_reason = client.availability(str(context.organization_id))
                if degraded_reason == "available":
                    degraded_reason = "service_error"
            for question in batch:
                skips.append(
                    {
                        "claim_id": str(question.examined.candidate.revision_id),
                        "peer_claim_id": str(question.peer.revision_id),
                        "reason": degraded_reason,
                    }
                )
            continue
        request_hash = judgment_cache_key(state, spec)
        for index, question in enumerate(batch):
            answer = response.answers.get(f"pair_{index}")
            noul = getattr(answer, "noul", None)
            if noul is None:
                skips.append(
                    {
                        "claim_id": str(question.examined.candidate.revision_id),
                        "peer_claim_id": str(question.peer.revision_id),
                        "reason": "bad_answer",
                    }
                )
                continue
            if noul < DUPLICATE_DECISIVE:
                continue
            duplicates_found += 1
            examined = question.examined.candidate
            peer = question.peer
            # Keep the older claim; propose merging the newer one into it.
            if (peer.as_of, peer.revision_id) < (examined.as_of, examined.revision_id):
                target, merge_into = examined, peer
            else:
                target, merge_into = peer, examined
            proposals.append(
                _Proposed(
                    kind=KnowledgeMaintenanceProposal.Kind.MERGE,
                    target_projection_id=target.projection_id,
                    target_revision_id=target.revision_id,
                    merge_into_revision_id=merge_into.revision_id,
                    rationale=(
                        "Suggested clean-up: the Nightly review found two claims that "
                        "state the same fact about the same subject, so a reviewer "
                        "should merge the newer one into the older one through the "
                        "governed path."
                    ),
                    judgment_receipt={
                        "model": response.model,
                        "request_hash": request_hash,
                        "input_tokens": response.input_tokens,
                        "output_tokens": response.output_tokens,
                        "purpose": "consolidation_duplicate_of",
                        "noul": round(float(noul), 3),
                    },
                )
            )
    return (
        proposals,
        skips,
        {
            "status": "applied" if not degraded else "degraded",
            "skip_reason": degraded_reason,
            "calls": calls,
            "pairs_asked": pairs_asked,
            "pairs_capped": pairs_dropped,
            "duplicates_found": duplicates_found,
            "degraded": degraded,
        },
    )


# --- alerts -------------------------------------------------------------------


def _alert_organization(context: KnowledgeRequestContext, *, using: str) -> Any:
    from users.models import Organization

    organization = Organization.objects.using(using).filter(id=context.organization_id).first()
    if organization is None:
        raise KnowledgeServiceError(
            "consolidation alert requires the organization row on the bound alias"
        )
    return organization


def _bind_alert_scope(context: KnowledgeRequestContext, *, using: str) -> None:
    from tenancy.rls import bind_organization_session

    if not bind_organization_session(str(context.organization_id), using=using):
        raise KnowledgeServiceError("consolidation alert scope could not be bound")


def _raise_alert(
    context: KnowledgeRequestContext,
    *,
    run_day: date,
    title: str,
    detail: str,
    payload: Mapping[str, Any],
    using: str,
) -> None:
    organization = _alert_organization(context, using=using)
    with transaction.atomic(using=using):
        _bind_alert_scope(context, using=using)
        upsert_deduplicated_alert_event(
            organization=organization,
            dedupe_key=ALERT_DEDUPE_KEY,
            category="system",
            severity=alert_error_severity(),
            title=title,
            message=detail,
            payload=dict(payload),
            using=using,
        )


def _resolve_alert(context: KnowledgeRequestContext, *, using: str) -> None:
    organization = _alert_organization(context, using=using)
    with transaction.atomic(using=using):
        _bind_alert_scope(context, using=using)
        resolve_deduplicated_alert_event(
            organization=organization,
            dedupe_key=ALERT_DEDUPE_KEY,
            resolved_at=timezone.now(),
            using=using,
        )


# --- the run ------------------------------------------------------------------


def _persist_proposals(
    context: KnowledgeRequestContext,
    proposals: list[_Proposed],
    *,
    run_day: date,
    using: str,
) -> int:
    """Append new proposals idempotently; same-day duplicates add nothing."""

    existing = set(
        KnowledgeMaintenanceProposal.objects.using(using)
        .filter(organization_id=context.organization_id, run_day=run_day)
        .values_list("kind", "target_key")
    )
    rows = []
    for proposal in proposals:
        target_key = (
            f"{proposal.target_projection_id}:{proposal.target_revision_id}"
            f"{'>' + str(proposal.merge_into_revision_id) if proposal.merge_into_revision_id else ''}"
        )
        if (proposal.kind, target_key) in existing:
            continue
        rows.append(
            KnowledgeMaintenanceProposal(
                organization_id=context.organization_id,
                kind=proposal.kind,
                target_projection_id=proposal.target_projection_id,
                target_revision_id=proposal.target_revision_id,
                merge_into_revision_id=proposal.merge_into_revision_id,
                target_key=target_key,
                rationale=proposal.rationale[:RATIONALE_MAX_CHARS],
                judgment_receipt=dict(proposal.judgment_receipt),
                run_day=run_day,
            )
        )
    if rows:
        KnowledgeMaintenanceProposal.objects.using(using).bulk_create(rows, batch_size=500)
    return len(rows)


def run_consolidation(
    context: KnowledgeRequestContext,
    *,
    as_of: datetime,
    client: JudgmentClient | None = None,
) -> dict[str, Any]:
    """Run one bounded Nightly review pass for one organization.

    Writes proposals only: accepted knowledge, retractions, and supersessions
    are never touched, and nothing is executed here.
    """

    _validate_context(context, write=True)
    as_of = _parse_observed_at(as_of)
    run_day = as_of.date()
    if not consolidation_enabled(context):
        return {
            "status": "disabled",
            "run_day": run_day.isoformat(),
            "proposals": 0,
            "activates_knowledge": False,
        }
    resolved_client = client or CLIENT
    using = current_tenant_db_alias()
    request_hash = _request_hash(
        CONSOLIDATION_OPERATION, str(context.organization_id), run_day.isoformat()
    )
    started = time.monotonic()
    with transaction.atomic(using=using):
        _bind_database_scope(context, using=using)
        replay = _existing_replay(
            context, operation=CONSOLIDATION_OPERATION, request_hash=request_hash
        )
        if replay is not None:
            return _with_receipt(*replay)

    try:
        # ONE short READ unit around every read below, and it CLOSES before the
        # Jev model call (``_ask_pairs``). The task body runs the job with no
        # enclosing transaction -- the base is segmented precisely so no
        # transaction is held across that call (task_outbox/envelope.py:49-56) --
        # so nothing binds before the first read here. Without this unit each
        # read ran with app.org_id UNSET and, once the application role loses
        # rolbypassrls, matched ZERO ROWS and raised nothing, reporting
        # "completed" over an empty candidate set.
        with transaction.atomic(using=using):
            _bind_database_scope(context, using=using)
            rollup = _rebuild_usage_rollup(context, as_of=as_of, run_day=run_day, using=using)
            # The usage rollup keeps rows for restricted projections too (they are
            # plain per-day read counts, rebuildable, and never rendered to a
            # caller); no proposal is ever built from one, because the examinable
            # set below excludes every restricted projection.
            candidates, restricted_count = _examinable_revisions(context, using=using)
            read_keys = _read_keys(context, run_day=run_day, using=using)
            previous = _previous_examined(context, as_of=as_of, using=using)
            ordered = _examine_order(candidates, read_keys=read_keys, previous=previous)
            selected = ordered[:MAX_CLAIMS_PER_NIGHT]
            has_more = len(ordered) > MAX_CLAIMS_PER_NIGHT
            examined = _examined_claims(context, selected=selected, using=using)

            proposals: list[_Proposed] = []
            decided: set[uuid.UUID] = set()
            for claim in examined:
                proposal = _deterministic_proposals(claim, read_keys=read_keys, as_of=as_of)
                if proposal is not None:
                    proposals.append(proposal)
                    decided.add(claim.candidate.revision_id)

            peer_texts = dict(
                AcceptedKnowledgeRevision.objects.using(using)
                .filter(
                    organization_id=context.organization_id,
                    id__in=[candidate.revision_id for candidate in candidates],
                )
                .values_list("id", "payload")
            )
            peer_texts = {
                claim_id: _accepted_claim_text(payload) for claim_id, payload in peer_texts.items()
            }
            questions, pairs_dropped = _pair_questions(
                examined,
                candidates,
                decided=decided,
                peer_texts=peer_texts,
            )

        jev_skips: list[dict[str, Any]] = []
        if questions:
            merge_proposals, jev_skips, jev = _ask_pairs(
                context, questions, client=resolved_client, pairs_dropped=pairs_dropped
            )
            proposals.extend(merge_proposals)
        else:
            jev = {
                "status": "not_needed",
                "skip_reason": None,
                "calls": 0,
                "pairs_asked": 0,
                "pairs_capped": 0,
                "duplicates_found": 0,
                "degraded": False,
            }

        with transaction.atomic(using=using):
            _bind_database_scope(context, using=using)
            persisted = _persist_proposals(context, proposals, run_day=run_day, using=using)
            proposal_rows = [
                {
                    "kind": proposal.kind,
                    "target_revision_id": str(proposal.target_revision_id),
                    "merge_into_revision_id": (
                        str(proposal.merge_into_revision_id)
                        if proposal.merge_into_revision_id
                        else None
                    ),
                }
                for proposal in proposals
            ]
            result = {
                "status": "completed",
                "run_day": run_day.isoformat(),
                "examined_count": len(examined),
                "examined_revision_ids": [str(claim.candidate.revision_id) for claim in examined],
                "candidate_count": len(candidates),
                "restricted_projection_count": restricted_count,
                "has_more": has_more,
                "proposals": proposal_rows,
                "proposal_counts": {
                    kind: sum(1 for proposal in proposals if proposal.kind == kind)
                    for kind in ("retire", "merge", "refresh")
                },
                "persisted_proposals": persisted,
                "rollup": rollup,
                "jev": {key: value for key, value in jev.items() if key != "degraded"},
                "skips": jev_skips[:SKIP_RECORD_LIMIT],
                "skip_count": len(jev_skips),
                "activates_knowledge": False,
            }
            receipt = _record_result(
                context,
                operation=CONSOLIDATION_OPERATION,
                request_hash=request_hash,
                result=result,
                started=started,
                object_count=len(proposals),
                metadata={
                    "run_day": run_day.isoformat(),
                    "flag": FLAG,
                    "judge": {
                        "job": "consolidation",
                        "status": "skipped" if jev.get("degraded") else str(jev.get("status")),
                        "skip_reason": jev.get("skip_reason"),
                        "calls": jev.get("calls"),
                        "pairs_asked": jev.get("pairs_asked"),
                    },
                },
            )
    except Exception as exc:
        _raise_alert(
            context,
            run_day=run_day,
            title="Nightly review failed",
            detail=(
                f"The Nightly review for {run_day.isoformat()} failed with "
                f"{type(exc).__name__} and wrote no proposals. The next successful "
                "run replaces this alert."
            ),
            payload={
                "run_day": run_day.isoformat(),
                "error_type": type(exc).__name__,
                "error": str(exc)[:1000],
            },
            using=using,
        )
        raise

    if jev.get("degraded"):
        _raise_alert(
            context,
            run_day=run_day,
            title="Nightly review needs attention",
            detail=(
                "The Nightly review finished its rules but could not finish its "
                "duplicate checks, so only rule-based suggestions were written. "
                f"The recorded reason is {jev.get('skip_reason')}. The next run that "
                "completes its checks clears this alert."
            ),
            payload={
                "run_day": run_day.isoformat(),
                "skip_reason": jev.get("skip_reason"),
                "skip_count": len(jev_skips),
            },
            using=using,
        )
    else:
        _resolve_alert(context, using=using)
    return _with_receipt(result, receipt)


@shared_task(
    name=CONSOLIDATION_TASK_NAME,
    bind=True,
    max_retries=1,
    base=SegmentedTaskOutboxTask,
    lane=WorkLane.BEAT_FANOUT,
)
def run_consolidation_for_organization(
    self,
    organization_id: str,
    as_of: str,
    job: str = CONSOLIDATION_JOB,
) -> dict[str, Any]:
    """Run one nightly job for one bound organization: the Nightly review or dreaming.

    An unknown job is refused before any read or write. Each job replays its own
    receipt, so a task retry re-runs neither into duplicates.
    """

    # Imported lazily: organization_knowledge.tasks imports this module's
    # schedule family at load time, so a top-level import would cycle.
    from .tasks import _parse_scheduled_as_of

    if job not in NIGHTLY_JOBS:
        raise KnowledgeServiceError(f"unknown nightly job {job!r}")
    parsed_as_of = _parse_scheduled_as_of(as_of)
    if job == DREAMING_JOB:
        from .dreaming import dreaming_context, run_dreaming

        return run_dreaming(
            dreaming_context(organization_id=organization_id, night=parsed_as_of.date()),
            as_of=parsed_as_of,
        )
    day_key = parsed_as_of.date().isoformat()
    context = KnowledgeRequestContext.from_system_principal(
        organization=organization_id,
        actor_id="system:organization-knowledge-consolidation",
        permission_scope=(WRITE_PERMISSION,),
        purpose="Nightly review: suggest knowledge clean-up and fresh looks.",
        request_id=f"organization-knowledge-consolidation:{organization_id}:{day_key}",
        system_actor_reason="TaskOutbox delivered the registered nightly consolidation family.",
    )
    return run_consolidation(context, as_of=parsed_as_of)


__all__ = [
    "ALERT_DEDUPE_KEY",
    "CONSOLIDATION_JOB",
    "CONSOLIDATION_OPERATION",
    "CONSOLIDATION_TASK_NAME",
    "DREAMING_JOB",
    "FLAG",
    "NIGHTLY_JOBS",
    "MAX_CLAIMS_PER_NIGHT",
    "MAX_PAIR_QUESTIONS_PER_NIGHT",
    "NOT_READ_DAYS",
    "RETIRE_MIN_AGE_DAYS",
    "DUPLICATE_PEERS",
    "DUPLICATE_DECISIVE",
    "USAGE_RECEIPT_LIMIT",
    "USAGE_RECEIPT_WINDOW_DAYS",
    "consolidation_enabled",
    "nightly_review_enabled",
    "run_consolidation",
    "run_consolidation_for_organization",
    "set_nightly_review_enabled",
]
