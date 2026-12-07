"""Pre-screen: two-pass exclusion, the READY gate, and the no-judge case.

Ported from the source's ``backend/tests/test_trainer_prescreen.py``.
"""

from __future__ import annotations

from django.test import TestCase

from learning_support.judging import (
    register_personalization_judge,
    score_personalization,
)
from trainer.models import TrainerComparison, TrainerSession
from trainer.prescreen import (
    prescreen_comparison,
    run_session_prescreen,
    session_can_reach_ready,
    session_prescreen_summary,
)
from trainer.services import (
    approve_session_for_client_review,
    bulk_create_comparisons,
    create_trainer_session,
    try_mark_session_ready,
)
from trainer.tests.factories import make_member, make_organization, make_profile


def _mock_score(high: int, low: int):
    calls = {"count": 0}

    def score_fn(_inputs, subject, _body):
        calls["count"] += 1
        if "weak" in subject.lower():
            return {"overall_score": low}
        return {"overall_score": high}

    return score_fn, calls


class PrescreenTests(TestCase):
    def setUp(self):
        self.organization = make_organization()
        self.user = make_member(organization=self.organization)
        self.profile = make_profile(organization=self.organization, name="Segment A")

    def _comparison(self, *, subject_a="Strong opener", subject_b="weak opener"):
        session = create_trainer_session(
            organization=self.organization, context_profile=self.profile
        )
        return bulk_create_comparisons(
            session=session,
            rows=[
                {
                    "assigned_to": self.user,
                    "contact_ref": {"judge_inputs": {"step_goal": "book a meeting"}},
                    "candidate_a": {"subject": subject_a, "body": "Uses a concrete signal."},
                    "candidate_b": {"subject": subject_b, "body": "Generic copy."},
                }
            ],
        )[0]

    def test_session_starts_with_the_preset_variants(self):
        session = create_trainer_session(
            organization=self.organization,
            context_profile=self.profile,
            created_by=self.user,
        )

        self.assertEqual(session.status, TrainerSession.Status.GENERATING)
        self.assertGreaterEqual(len(session.weighting_variants), 3)
        self.assertEqual(
            [variant["variant_key"] for variant in session.weighting_variants][0], "baseline"
        )

    def test_a_candidate_that_fails_twice_is_excluded(self):
        comparison = self._comparison()
        score_fn, _calls = _mock_score(high=82, low=41)

        prescreen_comparison(comparison, floor_score=60, score_fn=score_fn)
        comparison.refresh_from_db()

        self.assertTrue(comparison.judge_prescreen["candidate_a"]["passed"])
        self.assertTrue(comparison.judge_prescreen["candidate_b"]["excluded"])
        self.assertTrue(comparison.judge_prescreen["candidate_b"]["regeneration_attempted"])
        self.assertEqual(
            comparison.prescreen_status, TrainerComparison.PrescreenStatus.EXCLUDED
        )

    def test_a_pair_where_both_sides_fail_is_excluded_not_passed(self):
        """A failing candidate always gets the regeneration pass, so a failing
        candidate is always EXCLUDED. ``FAILED`` is therefore unreachable from this
        path — kept in the model because the source keeps it, and asserted here as
        unreachable rather than pretended away."""

        comparison = self._comparison(subject_a="weak one", subject_b="weak two")
        score_fn, _calls = _mock_score(high=90, low=40)

        prescreen_comparison(comparison, floor_score=60, score_fn=score_fn)
        comparison.refresh_from_db()

        self.assertEqual(
            comparison.prescreen_status, TrainerComparison.PrescreenStatus.EXCLUDED
        )
        self.assertTrue(comparison.judge_prescreen["candidate_a"]["excluded"])
        self.assertTrue(comparison.judge_prescreen["candidate_b"]["excluded"])

    def test_both_sides_passing_marks_the_pair_passed(self):
        comparison = self._comparison()
        score_fn, _calls = _mock_score(high=90, low=90)

        prescreen_comparison(comparison, floor_score=60, score_fn=score_fn)
        comparison.refresh_from_db()

        self.assertEqual(
            comparison.prescreen_status, TrainerComparison.PrescreenStatus.PASSED
        )

    def test_an_empty_candidate_is_excluded_without_calling_the_judge(self):
        comparison = self._comparison(subject_a="", subject_b="")
        comparison.candidate_a = {}
        comparison.save(update_fields=["candidate_a", "updated_at"])
        score_fn, calls = _mock_score(high=90, low=90)

        prescreen_comparison(comparison, floor_score=60, score_fn=score_fn)

        self.assertEqual(calls["count"], 1)  # only candidate_b was scored
        comparison.refresh_from_db()
        self.assertEqual(
            comparison.prescreen_status, TrainerComparison.PrescreenStatus.EXCLUDED
        )

    def test_ready_needs_both_the_target_and_operator_approval(self):
        session = create_trainer_session(
            organization=self.organization,
            context_profile=self.profile,
            target_comparisons_per_user=1,
        )
        bulk_create_comparisons(
            session=session,
            rows=[
                {
                    "assigned_to": self.user,
                    "contact_ref": {"judge_inputs": {}},
                    "candidate_a": {"subject": "Strong", "body": "Body"},
                    "candidate_b": {"subject": "Also strong", "body": "Body"},
                }
            ],
        )
        score_fn, _ = _mock_score(high=90, low=90)
        run_session_prescreen(session, score_fn=score_fn)

        ready, summary = session_can_reach_ready(session)
        self.assertTrue(summary["meets_target"])
        self.assertFalse(summary["operator_approved"])
        self.assertFalse(ready)

        approve_session_for_client_review(session=session, approved_by=self.user)
        ready, _summary = try_mark_session_ready(session)
        session.refresh_from_db()
        self.assertTrue(ready)
        self.assertEqual(session.status, TrainerSession.Status.READY)

    def test_low_scores_cannot_supply_enough_passed_comparisons(self):
        session = create_trainer_session(
            organization=self.organization,
            context_profile=self.profile,
            target_comparisons_per_user=2,
        )
        bulk_create_comparisons(
            session=session,
            rows=[
                {
                    "assigned_to": self.user,
                    "candidate_a": {"subject": "weak", "body": ""},
                    "candidate_b": {"subject": "weak too", "body": ""},
                },
                {
                    "assigned_to": self.user,
                    "candidate_a": {"subject": "weak", "body": ""},
                    "candidate_b": {"subject": "weak too", "body": ""},
                },
            ],
        )
        score_fn, _ = _mock_score(high=40, low=35)

        summary = run_session_prescreen(session, score_fn=score_fn)

        self.assertEqual(summary["passed_comparisons"], 0)
        self.assertFalse(summary["meets_target"])

    def test_summary_counts_every_prescreen_status(self):
        session = create_trainer_session(
            organization=self.organization, context_profile=self.profile
        )
        bulk_create_comparisons(
            session=session,
            rows=[
                {
                    "assigned_to": self.user,
                    "candidate_a": {"subject": "Strong", "body": "Body"},
                    "candidate_b": {"subject": "Strong too", "body": "Body"},
                }
            ],
        )

        summary = session_prescreen_summary(session)

        self.assertEqual(
            set(summary["counts_by_status"]),
            {choice for choice, _label in TrainerComparison.PrescreenStatus.choices},
        )
        self.assertEqual(summary["counts_by_status"]["pending"], 1)


class NoJudgeTests(TestCase):
    """With no judge registered, nothing is scored and nothing is claimed.

    This is the case the extraction must not paper over: the source called an LLM
    judge here. Returning 0 would exclude every pair; returning a pass would admit
    unscored pairs into training data. Both are silent corruption, so the
    comparison stays PENDING and says why.
    """

    def setUp(self):
        self.organization = make_organization()
        self.user = make_member(organization=self.organization)
        self.profile = make_profile(organization=self.organization)
        session = create_trainer_session(
            organization=self.organization, context_profile=self.profile
        )
        self.comparison = bulk_create_comparisons(
            session=session,
            rows=[
                {
                    "assigned_to": self.user,
                    "candidate_a": {"subject": "A", "body": "Body A"},
                    "candidate_b": {"subject": "B", "body": "Body B"},
                }
            ],
        )[0]
        self.session = session

    def test_unregistered_judge_raises_rather_than_scoring(self):
        from learning_support.judging import JudgeUnavailable

        with self.assertRaises(JudgeUnavailable):
            score_personalization(judge_inputs={}, subject="A", body="Body")

    def test_prescreen_reports_judge_unavailable_and_leaves_the_pair_pending(self):
        result = prescreen_comparison(self.comparison, floor_score=60)

        self.assertTrue(result["judge_unavailable"])
        self.comparison.refresh_from_db()
        self.assertEqual(
            self.comparison.prescreen_status, TrainerComparison.PrescreenStatus.PENDING
        )
        self.assertIn("judge_unavailable", self.comparison.judge_prescreen)

    def test_session_summary_surfaces_judge_unavailable(self):
        summary = run_session_prescreen(self.session)

        self.assertTrue(summary["judge_unavailable"])
        self.assertFalse(summary["meets_target"])

    def test_a_registered_judge_scores_the_pair(self):
        unregister = register_personalization_judge(
            lambda _inputs, subject, _body: {"overall_score": 90 if subject == "A" else 30}
        )
        self.addCleanup(unregister)

        prescreen_comparison(self.comparison, floor_score=60)

        self.comparison.refresh_from_db()
        self.assertEqual(
            self.comparison.prescreen_status, TrainerComparison.PrescreenStatus.EXCLUDED
        )
        self.assertNotIn("judge_unavailable", self.comparison.judge_prescreen)
