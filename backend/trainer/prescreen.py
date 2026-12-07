"""Pre-screen: score both candidates and decide whether a pair is worth showing.

Ported from ``backend/trainer/prescreen.py``. The source's two-pass rule is
preserved exactly: a candidate that scores below the session floor gets ONE
regeneration attempt (a second scoring pass), and only a candidate that still
fails after that attempt is EXCLUDED. A pair is shown only when both sides pass.

WHERE THE JUDGE COMES FROM
--------------------------
``score_fn`` is injected by the caller when it has one (the source's tests and
its generation task do). With no ``score_fn``, the score comes from
:func:`learning_support.judging.score_personalization`, which — whenever an
organization is supplied, and it always is inside the pre-screen loop — asks
THAT WORKSPACE's configured model, through
:mod:`learning_support.personalization_judge`. No model, no key, or a failed
run is a refusal with a reason, never a default score.

NO JUDGE IS NOT A PASS. When no judge is registered the port raises
``JudgeUnavailable``; this module catches it, records
``judge_unavailable`` on the comparison, and leaves ``prescreen_status``
PENDING. Nothing is scored, nothing is excluded, and the session cannot reach
READY — which is the honest state. The alternative (a zero score, or a default
pass) would corrupt training data silently in one direction or the other.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

from .models import TrainerComparison, TrainerSession

JudgeScoreFn = Callable[[Mapping[str, Any], str, str], Mapping[str, Any]]


@dataclass(frozen=True)
class PrescreenResult:
    overall_score: int
    passed: bool
    excluded: bool
    details: dict[str, Any]


def extract_candidate_copy(candidate: Mapping[str, Any]) -> tuple[str, str]:
    subject = str(candidate.get("subject") or "").strip()
    body = str(candidate.get("body") or "").strip()
    return subject, body


def score_candidate(
    *,
    candidate: Mapping[str, Any],
    judge_inputs: Mapping[str, Any],
    floor_score: int,
    score_fn: Optional[JudgeScoreFn] = None,
    regeneration_attempted: bool = False,
    organization: Any = None,
) -> PrescreenResult:
    """Score one candidate. Raises ``JudgeUnavailable`` when nothing can score it."""

    subject, body = extract_candidate_copy(candidate)
    if not subject and not body:
        return PrescreenResult(
            overall_score=0,
            passed=False,
            excluded=True,
            details={"reason": "empty_candidate"},
        )

    if score_fn is None:
        from learning_support.judging import score_personalization

        judge_result = score_personalization(
            judge_inputs=judge_inputs,
            subject=subject,
            body=body,
            organization=organization,
        )
    else:
        judge_result = score_fn(judge_inputs, subject, body)

    overall = int(judge_result.get("overall_score") or 0)
    passed = overall >= floor_score
    excluded = not passed and regeneration_attempted
    return PrescreenResult(
        overall_score=overall,
        passed=passed,
        excluded=excluded,
        details=dict(judge_result),
    )


def prescreen_comparison(
    comparison: TrainerComparison,
    *,
    floor_score: int,
    score_fn: Optional[JudgeScoreFn] = None,
    organization: Any = None,
) -> dict[str, Any]:
    """Score both sides and persist the verdict on the comparison.

    ``organization`` is what selects the workspace's own model. It is a
    parameter rather than something this function infers, because the process may
    serve several organizations and only the caller knows which one this pair
    belongs to. ``run_session_prescreen`` — the one production entry point —
    always supplies it; a direct call without it uses the process-registered
    judge, which is the injection seam the tests use.
    """

    from learning_support.judging import JudgeUnavailable

    judge_inputs = comparison.contact_ref.get("judge_inputs") or {}
    owner = organization
    results: dict[str, Any] = {}

    try:
        for side in ("candidate_a", "candidate_b"):
            candidate = getattr(comparison, side) or {}
            first_pass = score_candidate(
                candidate=candidate,
                judge_inputs=judge_inputs,
                floor_score=floor_score,
                score_fn=score_fn,
                regeneration_attempted=False,
                organization=owner,
            )
            if first_pass.passed:
                results[side] = {
                    "overall_score": first_pass.overall_score,
                    "passed": True,
                    "excluded": False,
                    "regeneration_attempted": False,
                    "details": first_pass.details,
                }
                continue

            retry = score_candidate(
                candidate=candidate,
                judge_inputs=judge_inputs,
                floor_score=floor_score,
                score_fn=score_fn,
                regeneration_attempted=True,
                organization=owner,
            )
            results[side] = {
                "overall_score": retry.overall_score,
                "passed": retry.passed,
                "excluded": retry.excluded,
                "regeneration_attempted": True,
                "details": retry.details,
            }
    except JudgeUnavailable as error:
        # Reported, not swallowed: the comparison stays PENDING and says why.
        payload = {"judge_unavailable": True, "error": str(error)}
        comparison.judge_prescreen = payload
        comparison.save(update_fields=["judge_prescreen", "updated_at"])
        return payload

    both_passed = results["candidate_a"]["passed"] and results["candidate_b"]["passed"]
    any_excluded = results["candidate_a"]["excluded"] or results["candidate_b"]["excluded"]

    if both_passed:
        status = TrainerComparison.PrescreenStatus.PASSED
    elif any_excluded:
        status = TrainerComparison.PrescreenStatus.EXCLUDED
    else:
        status = TrainerComparison.PrescreenStatus.FAILED

    comparison.judge_prescreen = results
    comparison.prescreen_status = status
    comparison.save(update_fields=["judge_prescreen", "prescreen_status", "updated_at"])

    return results


def count_passed_comparisons(session: TrainerSession) -> int:
    return session.comparisons.filter(
        prescreen_status=TrainerComparison.PrescreenStatus.PASSED
    ).count()


def session_prescreen_summary(session: TrainerSession) -> dict[str, Any]:
    comparisons = session.comparisons.all()
    by_status: dict[str, int] = {}
    for status, _label in TrainerComparison.PrescreenStatus.choices:
        by_status[status] = comparisons.filter(prescreen_status=status).count()
    passed = by_status.get(TrainerComparison.PrescreenStatus.PASSED, 0)
    return {
        "target_comparisons_per_user": session.target_comparisons_per_user,
        "passed_comparisons": passed,
        "counts_by_status": by_status,
        "meets_target": passed >= session.target_comparisons_per_user,
        "operator_approved": session.operator_approved_at is not None,
    }


def session_can_reach_ready(session: TrainerSession) -> tuple[bool, dict[str, Any]]:
    """READY needs BOTH the passed-comparison target and operator sign-off."""

    summary = session_prescreen_summary(session)
    ready = summary["meets_target"] and summary["operator_approved"]
    return ready, summary


def run_session_prescreen(
    session: TrainerSession,
    *,
    score_fn: Optional[JudgeScoreFn] = None,
) -> dict[str, Any]:
    """Pre-screen every pending comparison in the session, then report.

    Upstream this had no HTTP entrypoint: the source called it from its
    generation task, which is outside this slice, so a standalone trainer could
    not pre-screen anything. ``trainer.views`` now exposes it to an administrator
    of the owning organization; the scoring itself is unchanged and no caller
    can hand it a score.
    """

    session.status = TrainerSession.Status.PRESCREENING
    session.save(update_fields=["status", "updated_at"])

    judge_unavailable = False
    refusal_reason = ""
    pending = session.comparisons.filter(prescreen_status=TrainerComparison.PrescreenStatus.PENDING)
    for comparison in pending:
        result = prescreen_comparison(
            comparison,
            floor_score=session.prescreen_floor_score,
            score_fn=score_fn,
            organization=session.organization,
        )
        if result.get("judge_unavailable"):
            judge_unavailable = True
            # Every pending pair answers with the same refusal, so the last one
            # is as good as the first and the operator gets a sentence to act on.
            refusal_reason = str(result.get("error") or "")

    _ready, summary = session_can_reach_ready(session)
    summary["judge_unavailable"] = judge_unavailable
    summary["judge_refusal"] = refusal_reason
    return summary
