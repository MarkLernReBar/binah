"""The personalization-quality judge port the trainer pre-screen scores candidates with.

In the source tree this is ``ai_agents.llm_judge.PersonalizationQualityJudge`` —
an LLM call. That module belongs to a different extraction root and needs a live
provider, and this slice must be provable without a paid call.

So the JUDGE IS A PORT here, and the contract is the source's own:
``trainer.prescreen`` already accepts an injected ``score_fn``, and this module
is what an un-injected call resolves to. ``JudgeInputs`` keeps the source field
names, so an adapter over the real judge is a pass-through.

TWO WAYS TO RESOLVE A JUDGE, AND THE ORGANIZATION DECIDES WHICH
--------------------------------------------------------------
``score_personalization(organization=...)`` asks the WORKSPACE's own model, via
:mod:`learning_support.personalization_judge`. That is the production path: one
process serves many organizations, each with its own provider row, so a single
process-wide scorer could not be correct for more than one tenant. Called with
no organization, the function uses the single registered process judge — the
seam ``trainer.prescreen``'s callers and tests inject through.

FAILURE IS EXPLICIT, NEVER A SCORE. With no judge available, the call raises
:class:`JudgeUnavailable`. It does not return 0, an empty mapping, or a passing
default: a fabricated score would either exclude a good comparison or let a bad
one through, and both are silent training-data corruption.
``trainer.prescreen`` catches the exception and reports ``judge_unavailable`` on
the comparison, leaving it PENDING — which is the truth, and is visible in the
session summary.

Registration mirrors the source's provider-registration seam
(``organization_knowledge.context_profile_lenses``): one slot, idempotent,
returns an unregister function that only clears the slot if it still holds the
handler it registered.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

#: ``(judge_inputs, subject, body) -> {"overall_score": int, ...}``.
#: Exactly the callable shape ``trainer.prescreen.score_candidate`` already takes.
JudgeScoreFn = Callable[[Mapping[str, Any], str, str], Mapping[str, Any]]


class JudgeUnavailable(RuntimeError):
    """No personalization-quality judge is registered in this process.

    Raised rather than logged and continued: a pre-screen that cannot score is
    not a pre-screen that passed, and the caller has to say so on the row.
    """


@dataclass(frozen=True)
class JudgeInputs:
    """What the judge is told about the recipient and the step being written.

    Field-for-field the source's ``ai_agents.llm_judge.JudgeInputs``, so an
    adapter over the real judge passes them through without a translation table.
    """

    relationship_context: str = ""
    step_goal: str = ""
    recipient_anecdotes: Mapping[str, Any] = field(default_factory=dict)
    research: Mapping[str, Any] = field(default_factory=dict)
    narrative_pillar: str = ""
    value_props: Any = None


def build_judge_inputs(raw: Mapping[str, Any] | None) -> JudgeInputs:
    """Coerce a stored ``contact_ref["judge_inputs"]`` blob into typed inputs.

    ``None`` and every wrong-typed member degrade to the empty value rather than
    raising: the stored blob is operator/ingestion data, and a missing anecdote
    must not stop a comparison from being scored.
    """

    payload = raw if isinstance(raw, Mapping) else {}
    anecdotes = payload.get("recipient_anecdotes")
    research = payload.get("research")
    return JudgeInputs(
        relationship_context=str(payload.get("relationship_context") or ""),
        step_goal=str(payload.get("step_goal") or ""),
        recipient_anecdotes=anecdotes if isinstance(anecdotes, Mapping) else {},
        research=research if isinstance(research, Mapping) else {},
        narrative_pillar=str(payload.get("narrative_pillar") or ""),
        value_props=payload.get("value_props"),
    )


_judge: JudgeScoreFn | None = None


def register_personalization_judge(judge: JudgeScoreFn) -> Callable[[], None]:
    """Install the judge this process scores candidates with.

    One slot, so registering again REPLACES rather than accumulating scorers —
    two scorers would make a pre-screen result depend on registration order.
    """

    global _judge
    if not callable(judge):
        raise TypeError("judge must be callable")
    _judge = judge

    def unregister() -> None:
        global _judge
        if _judge is judge:
            _judge = None

    return unregister


def personalization_judge_available() -> bool:
    return _judge is not None


def score_personalization(
    *,
    judge_inputs: Mapping[str, Any] | JudgeInputs,
    subject: str,
    body: str,
    organization: Any = None,
) -> Mapping[str, Any]:
    """Score one candidate, or raise :class:`JudgeUnavailable`.

    Accepts the raw stored mapping (what ``trainer.prescreen`` holds) or an
    already-built :class:`JudgeInputs`.

    ``organization`` selects the workspace's own model (see the module
    docstring). It is a parameter rather than ambient context because the caller
    — a pre-screen loop — knows the session's organization and the process may
    be serving several.
    """

    if organization is not None:
        from .personalization_judge import score_with_workspace_provider

        return score_with_workspace_provider(
            organization=organization,
            judge_inputs=judge_inputs,
            subject=subject,
            body=body,
        )

    judge = _judge
    if judge is None:
        raise JudgeUnavailable(
            "no personalization-quality judge is registered; "
            "register one with learning_support.judging.register_personalization_judge"
        )
    inputs = judge_inputs if isinstance(judge_inputs, JudgeInputs) else build_judge_inputs(judge_inputs)
    return judge(inputs, subject, body)
