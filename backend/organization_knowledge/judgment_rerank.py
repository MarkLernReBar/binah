"""Slice 1 judge job: shared-state Jev rerank of the first recall rows.

The job takes the first ``RERANK_MAX_CANDIDATES`` rows in recall order, builds
one shared state ``{query, candidates}`` server-side after authorization, and
asks one noul question per candidate ("does this claim help answer the
query?"), at most ``MAX_QUESTIONS_PER_REQUEST`` questions per request and at
most two requests in parallel — so one judged read spends two bucket tokens.

One monotonic deadline bounds the whole step. Each request is given only the
budget that remains when it starts, and the parallel requests are waited on
with ``concurrent.futures.wait(..., timeout=remaining)``. At the deadline the
step stops waiting and returns recall order with ``skip_reason="timeout"``.
Stragglers are abandoned, never cancelled: a blocked thread cannot be
cancelled, so the pool is a small module-level executor (never wrapped in a
``with`` block, whose exit would wait for every thread) and an abandoned
thread ends on its own httpx timeout.

The job only reorders. No candidate is dropped, no hard cut is applied, and
any failure returns the caller's recall order untouched (fail closed, PRD
Slice 1). Ties break on the recall order, and scores are rounded to three
decimals so a result is replayable.
"""

from __future__ import annotations

import concurrent.futures
import threading
import time
from typing import Any, NamedTuple, Sequence

from task_outbox import paid_call_scope

from .judgment import (
    CLIENT,
    DECISION_OK,
    JEV_MODEL_PIN,
    MAX_QUESTIONS_PER_REQUEST,
    JudgmentClient,
    NoulAnswer,
    NoulQuestion,
    SKIP_BAD_RESPONSE,
    SKIP_BREAKER_OPEN,
    SKIP_CREDENTIAL_REJECTED,
    SKIP_NO_CREDITS,
    SKIP_RATE_LIMITED,
    SKIP_HTTP_ERROR,
    SKIP_OVER_BUDGET,
    SKIP_THROTTLED,
    SKIP_TIMEOUT,
    SKIP_UNCONFIGURED,
    judgment_cache_key,
)

# Decisions that mean a request actually reached the wire (spent transport
# and possibly tokens), as opposed to skipped before the call.
# FAULT-3: FAULT-1 split 401/402/429 out of ``http_error``; those requests reached the wire too.
_WIRE_STATUSES = frozenset(
    {
        DECISION_OK,
        SKIP_TIMEOUT,
        SKIP_HTTP_ERROR,
        SKIP_BAD_RESPONSE,
        SKIP_CREDENTIAL_REJECTED,
        SKIP_NO_CREDITS,
        SKIP_RATE_LIMITED,
    }
)

RERANK_JOB = "rerank"
FLAG = "knowledge_judgment_rerank_enabled"

RERANK_DEADLINE_SECONDS = 2.0
RERANK_MAX_CANDIDATES = 32
RERANK_CANDIDATE_TEXT_CHARS = 400
RERANK_PARALLEL_REQUESTS = 2

# Placeholder price per 1M input tokens, derived from the Jev cookbook numbers
# in the PRD (1,200 one-pair calls at ~1.3K input tokens cost $0.0645, so
# $0.0645 / (1200 * 1300 / 1e6) ~= $0.0413). Re-pin from measured usage when
# the first live report lands; receipts keep tokens so the estimate can be
# recomputed without a re-read.
JEV_INPUT_PRICE_USD_PER_MILLION = 0.0413

RERANK_SKIP_DISABLED = "disabled"
RERANK_SKIP_NOT_NEEDED = "not_needed"

# Skip reasons this job can report, all passthrough from the client plus the
# two pre-call skips. Kept as a frozenset for validation and reporting.
RERANK_SKIP_REASONS = frozenset(
    {
        SKIP_BAD_RESPONSE,
        SKIP_BREAKER_OPEN,
        SKIP_HTTP_ERROR,
        SKIP_OVER_BUDGET,
        SKIP_THROTTLED,
        SKIP_TIMEOUT,
        SKIP_UNCONFIGURED,
        RERANK_SKIP_DISABLED,
        RERANK_SKIP_NOT_NEEDED,
    }
)

_POOL: concurrent.futures.ThreadPoolExecutor | None = None
_POOL_LOCK = threading.Lock()


def _pool() -> concurrent.futures.ThreadPoolExecutor:
    """Small module-level pool; created on first use, never joined per step."""
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = concurrent.futures.ThreadPoolExecutor(
                max_workers=RERANK_PARALLEL_REQUESTS,
                thread_name_prefix="jev-rerank",
            )
        return _POOL


def rerank_enabled(context: Any) -> bool:
    """Read the per-org kill switch from ``Organization.settings``.

    Mirrors ``judgment_triage.triage_enabled``. Off (the default) means the
    read paths make zero outbound judge calls.
    """
    from users.models import Organization

    row = Organization.objects.filter(id=context.organization_id).first()
    if row is None:
        return False
    return (row.settings or {}).get(FLAG) is True


class RerankCandidate(NamedTuple):
    """One authorized row offered to the judge, after authorization."""

    ref: str
    object_type: str
    subject_ref: str
    text: str

    def as_state(self) -> dict[str, str]:
        return {
            "ref": self.ref,
            "object_type": self.object_type,
            "subject_ref": self.subject_ref,
            "text": self.text[:RERANK_CANDIDATE_TEXT_CHARS],
        }


class RerankOutcome(NamedTuple):
    """Judge-step result: the new order of judged rows, or the skip reason.

    ``order`` indexes into the candidate sequence the caller passed (only the
    first ``RERANK_MAX_CANDIDATES`` rows are judged). When ``applied`` is
    false, ``order`` is empty and the caller keeps recall order.
    """

    applied: bool
    order: tuple[int, ...]
    skip_reason: str | None
    model: str | None
    request_hash: str
    calls: int
    latency_ms: int
    input_tokens: int
    output_tokens: int
    effect: str
    cost_usd_est: float
    judged_count: int


def _skipped_outcome(
    reason: str,
    *,
    started: float,
    model: str | None = None,
    request_hash: str = "",
    calls: int = 0,
    judged_count: int = 0,
) -> RerankOutcome:
    return RerankOutcome(
        applied=False,
        order=(),
        skip_reason=reason,
        model=model,
        request_hash=request_hash,
        calls=calls,
        latency_ms=max(0, int((time.monotonic() - started) * 1000)),
        input_tokens=0,
        output_tokens=0,
        effect="none",
        cost_usd_est=0.0,
        judged_count=judged_count,
    )


def skipped_outcome(reason: str) -> RerankOutcome:
    """Zeroed skip outcome for pre-call skips (flag off, nothing to judge)."""
    return RerankOutcome(
        applied=False,
        order=(),
        skip_reason=reason,
        model=None,
        request_hash="",
        calls=0,
        latency_ms=0,
        input_tokens=0,
        output_tokens=0,
        effect="none",
        cost_usd_est=0.0,
        judged_count=0,
    )


def judge_metadata(outcome: RerankOutcome) -> dict[str, Any]:
    """The PRD 5.4 ``judge`` block for ``KnowledgeAccessReceipt.metadata``."""
    return {
        "job": RERANK_JOB,
        "status": "applied" if outcome.applied else "skipped",
        "skip_reason": outcome.skip_reason,
        "model": outcome.model,
        "request_hash": outcome.request_hash,
        "calls": outcome.calls,
        "latency_ms": outcome.latency_ms,
        "input_tokens": outcome.input_tokens,
        "output_tokens": outcome.output_tokens,
        "effect": outcome.effect,
        "cost_usd_est": outcome.cost_usd_est,
    }


def rerank_candidates(
    *,
    organization_id: str,
    query: str,
    candidates: Sequence[RerankCandidate],
    client: JudgmentClient | None = None,
    deadline: float | None = None,
) -> RerankOutcome:
    """Rerank the first ``RERANK_MAX_CANDIDATES`` candidates for ``query``.

    Returns the applied order (indexes into ``candidates``) or a skip reason
    with ``applied=False``. Never raises because the judge failed and never
    drops a candidate: rows beyond the judged window keep recall order at the
    caller.
    """
    started = time.monotonic()
    if deadline is None:
        deadline = started + RERANK_DEADLINE_SECONDS
    selected = list(candidates)[:RERANK_MAX_CANDIDATES]
    if not str(query or "").strip() or len(selected) < 2:
        return _skipped_outcome(RERANK_SKIP_NOT_NEEDED, started=started, judged_count=len(selected))

    active_client = client or CLIENT
    state = {
        "job": RERANK_JOB,
        "query": str(query),
        "candidates": [candidate.as_state() for candidate in selected],
    }
    questions: dict[str, NoulQuestion] = {}
    for index, candidate in enumerate(selected):
        questions[f"q{index}"] = NoulQuestion(
            instructions=(f'Does the claim "{candidate.ref}" in the state help answer the query?')
        )
    # One hash covers the whole step: the shared state plus every question
    # actually asked. With a single request this is exactly the per-request
    # judgment_receipt.request_hash.
    request_hash = judgment_cache_key(state, questions)

    items = list(questions.items())
    chunks = [
        dict(items[start : start + MAX_QUESTIONS_PER_REQUEST])
        for start in range(0, len(items), MAX_QUESTIONS_PER_REQUEST)
    ]
    futures = [
        _pool().submit(  # FAULT-3: the stage scope rides into the pool thread
            paid_call_scope.carry(active_client.decide_with_status),
            organization_id=organization_id,
            state=state,
            questions=chunk,
            deadline=deadline,
        )
        for chunk in chunks
    ]
    done, not_done = concurrent.futures.wait(futures, timeout=max(0.0, deadline - time.monotonic()))
    if not_done:
        # Deadline reached: stop waiting, keep recall order. The straggler
        # futures are abandoned; their threads end on their own httpx timeout
        # and their results are never read.
        return _skipped_outcome(
            SKIP_TIMEOUT,
            started=started,
            model=JEV_MODEL_PIN,
            request_hash=request_hash,
            calls=len(futures),
            judged_count=len(selected),
        )

    decisions = []
    for future in futures:
        try:
            decisions.append(future.result())
        except Exception:
            # A worker exception is a judge failure, not a caller failure:
            # fail closed to recall order with the closest reason.
            return _skipped_outcome(
                SKIP_BAD_RESPONSE,
                started=started,
                model=JEV_MODEL_PIN,
                request_hash=request_hash,
                calls=len(futures),
                judged_count=len(selected),
            )
    wire_calls = 0
    for decision in decisions:
        if decision.status in _WIRE_STATUSES:
            wire_calls += 1
        if not decision.ok or decision.response is None:
            return _skipped_outcome(
                decision.status,
                started=started,
                model=JEV_MODEL_PIN,
                request_hash=request_hash,
                calls=wire_calls,
                judged_count=len(selected),
            )

    answers: dict[str, Any] = {}
    input_tokens = 0
    output_tokens = 0
    for decision in decisions:
        assert decision.response is not None  # guarded above
        answers.update(decision.response.answers)
        input_tokens += decision.response.input_tokens
        output_tokens += decision.response.output_tokens

    scores: list[float] = []
    for index in range(len(selected)):
        answer = answers.get(f"q{index}")
        if not isinstance(answer, NoulAnswer):
            return _skipped_outcome(
                SKIP_BAD_RESPONSE,
                started=started,
                model=JEV_MODEL_PIN,
                request_hash=request_hash,
                calls=len(futures),
                judged_count=len(selected),
            )
        scores.append(round(float(answer.noul), 3))

    # Probability descending, rounded to three decimals; ties keep recall order.
    order = tuple(sorted(range(len(selected)), key=lambda index: (-scores[index], index)))
    moved = sum(1 for position, index in enumerate(order) if index != position)
    latency_ms = max(0, int((time.monotonic() - started) * 1000))
    return RerankOutcome(
        applied=True,
        order=order,
        skip_reason=None,
        model=JEV_MODEL_PIN,
        request_hash=request_hash,
        calls=len(futures),
        latency_ms=latency_ms,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        effect=f"reordered:{moved}",
        cost_usd_est=round(input_tokens * JEV_INPUT_PRICE_USD_PER_MILLION / 1e6, 6),
        judged_count=len(selected),
    )
