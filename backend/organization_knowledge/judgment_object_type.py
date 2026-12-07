"""One Jev judgment per unmapped ``object_type``: the closest core kind, proposed.

The vocabulary is closed. A provider label that resolves through nothing is a
defect, not a new kind, so this job never invents one: it asks one batched choice
question per unmapped label over the declared core kinds, and the answer is a
**proposal for a human to confirm**. Nothing here writes a label, and an
unconfirmed proposal never classifies a read.

The probability mass gate is 0.80. A label whose winning mass does not clear the
bar stays unproposed and is surfaced as ``review`` with its distribution; an
``escalate`` is a result, never re-rolled. A skipped service is reported with its
skip reason and the caller degrades explicitly — no deterministic fallback is
allowed to look like judgment.

Every result carries the question, chosen value, mass, latency, cost, model and
tokens, so the caller can persist a per-judgment row. The existing client in
:mod:`organization_knowledge.judgment` is the only transport; there is no second
provider path.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any, NamedTuple

from .judgment import (
    CLIENT,
    DECISION_OK,
    JEV_MODEL_PIN,
    MAX_QUESTIONS_PER_REQUEST,
    ChoiceAnswer,
    ChoiceQuestion,
    JudgmentClient,
    judgment_cache_key,
)
from .object_types import CORE_KIND_DESCRIPTIONS, CORE_KINDS

#: The job name recorded on every proposal row and receipt.
OBJECT_TYPE_PROPOSAL_JOB = "object_type_proposal"

#: The alignment rule's gate: a judgment stands only above this probability mass.
MASS_GATE = 0.80

#: One bounded step. Jev is sub-second; a slow service must not hold a read open.
PROPOSAL_DEADLINE_SECONDS = 1.5

#: One request's worth of questions; labels beyond this are deferred, not guessed.
MAX_PROPOSALS = MAX_QUESTIONS_PER_REQUEST

PROPOSAL_PROPOSED = "proposed"
PROPOSAL_REVIEW = "review"

class ObjectTypeProposal(NamedTuple):
    """One judged label, with everything a human needs to confirm or refuse it."""

    object_type: str
    proposed_kind: str | None
    mass: float
    status: str
    question: str
    probabilities: dict[str, float]

    def as_row(self) -> dict[str, Any]:
        return {
            "object_type": self.object_type,
            "proposed_kind": self.proposed_kind,
            "mass": round(self.mass, 6),
            "status": self.status,
            "question": self.question,
            "probabilities": {
                kind: round(value, 6) for kind, value in sorted(self.probabilities.items())
            },
        }


class ObjectTypeProposalOutcome(NamedTuple):
    """The step's result: proposals, or the reason no judgment was made."""

    proposals: tuple[ObjectTypeProposal, ...]
    skip_reason: str | None
    model: str | None
    request_hash: str
    calls: int
    latency_ms: int
    input_tokens: int
    output_tokens: int
    cost_usd: float


def _question_for(object_type: str) -> ChoiceQuestion:
    return ChoiceQuestion(
        instructions=(
            f"A provider publishes knowledge labelled {object_type!r}. Which declared"
            " core kind does that knowledge belong to? Choose the closest kind; the"
            " vocabulary is closed and no new kind may be invented."
        ),
        criteria=dict(CORE_KIND_DESCRIPTIONS),
    )


def _skipped(
    reason: str,
    *,
    started: float,
    model: str | None = None,
    request_hash: str = "",
    calls: int = 0,
) -> ObjectTypeProposalOutcome:
    return ObjectTypeProposalOutcome(
        proposals=(),
        skip_reason=reason,
        model=model,
        request_hash=request_hash,
        calls=calls,
        latency_ms=max(0, int((time.monotonic() - started) * 1000)),
        input_tokens=0,
        output_tokens=0,
        cost_usd=0.0,
    )


def propose_object_type_kinds(
    *,
    organization_id: str,
    object_types: Sequence[str],
    client: JudgmentClient | None = None,
    deadline: float | None = None,
) -> ObjectTypeProposalOutcome:
    """Judge up to ``MAX_PROPOSALS`` unmapped labels in one bounded request."""

    started = time.monotonic()
    if deadline is None:
        deadline = started + PROPOSAL_DEADLINE_SECONDS
    labels = list(dict.fromkeys(str(value or "").strip() for value in object_types))
    labels = [label for label in labels if label][:MAX_PROPOSALS]
    if not labels:
        return _skipped("not_needed", started=started)

    active_client = client or CLIENT
    state = {
        "job": OBJECT_TYPE_PROPOSAL_JOB,
        "core_kinds": list(CORE_KINDS),
        "object_types": labels,
    }
    questions = {f"q{index}": _question_for(label) for index, label in enumerate(labels)}
    request_hash = judgment_cache_key(state, questions)
    remaining = max(0.0, deadline - time.monotonic())
    decision = active_client.decide_with_status(
        organization_id=organization_id,
        state=state,
        questions=questions,
        deadline=time.monotonic() + remaining,
    )
    latency_ms = max(0, int((time.monotonic() - started) * 1000))
    if decision.status != DECISION_OK or decision.response is None:
        return _skipped(
            decision.status,
            started=started,
            model=JEV_MODEL_PIN,
            request_hash=request_hash,
            calls=1,
        )

    response = decision.response
    proposals: list[ObjectTypeProposal] = []
    for index, label in enumerate(labels):
        answer = response.answers.get(f"q{index}")
        if not isinstance(answer, ChoiceAnswer):
            continue
        mass = float(answer.probabilities.get(answer.choice, 0.0))
        # A choice outside the closed set is a contract violation, not a kind.
        if answer.choice not in CORE_KINDS:
            continue
        proposals.append(
            ObjectTypeProposal(
                object_type=label,
                proposed_kind=answer.choice,
                mass=mass,
                status=PROPOSAL_PROPOSED if mass >= MASS_GATE else PROPOSAL_REVIEW,
                question=_question_for(label).instructions,
                probabilities=dict(answer.probabilities),
            )
        )
    if not proposals:
        return _skipped(
            "bad_response",
            started=started,
            model=response.model,
            request_hash=request_hash,
            calls=1,
        )
    return ObjectTypeProposalOutcome(
        proposals=tuple(proposals),
        skip_reason=None,
        model=response.model,
        request_hash=request_hash,
        calls=1,
        latency_ms=latency_ms,
        input_tokens=response.input_tokens,
        output_tokens=response.output_tokens,
        cost_usd=response.cost_usd,
    )


def outcome_metadata(outcome: ObjectTypeProposalOutcome) -> dict[str, Any]:
    """The persisted judgment block: what was asked, chosen, measured and spent."""

    return {
        "job": OBJECT_TYPE_PROPOSAL_JOB,
        "status": "applied" if outcome.proposals else "skipped",
        "skip_reason": outcome.skip_reason,
        "model": outcome.model,
        "request_hash": outcome.request_hash,
        "calls": outcome.calls,
        "latency_ms": outcome.latency_ms,
        "input_tokens": outcome.input_tokens,
        "output_tokens": outcome.output_tokens,
        "cost_usd": round(outcome.cost_usd, 8),
        "mass_gate": MASS_GATE,
        "proposals": [proposal.as_row() for proposal in outcome.proposals],
    }
