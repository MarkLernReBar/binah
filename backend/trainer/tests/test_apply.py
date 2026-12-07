"""Apply: tally the wins, nudge with learned preferences, publish, review.

Ported from the source's ``backend/tests/test_trainer_apply.py`` plus
``trainer/tests/test_preference_apply_generation_bridge.py``'s weight-resolution
assertions, retargeted at this build's calibrated-profile model.
"""

from __future__ import annotations

from django.test import TestCase

from learning_support.models import AIPreference
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.rls import tenant_database_unit_if_unbound
from trainer.apply import (
    PREFERENCE_WEIGHT_NUDGES,
    _normalize_weights,
    apply_learned_preferences_to_context_profile,
    build_applied_weights_review,
    record_applied_weights_review,
    session_ready_to_apply,
    tally_variant_wins,
)
from trainer.models import TrainerComparison, TrainerSession
from trainer.services import (
    approve_session_for_client_review,
    bulk_create_comparisons,
    create_trainer_session,
)
from trainer.tests.factories import make_member, make_organization, make_profile
from trainer.weights import resolve_trainer_data_source_weights

COMPANY_HEAVY = {
    "variant_key": "company_story_heavy",
    "label": "Company story heavy",
    "data_source_weights": {"company_research": 80, "prospect_research": 20},
}


class NormalizeWeightsTests(TestCase):
    def test_positive_weights_sum_to_exactly_one_hundred(self):
        self.assertEqual(sum(_normalize_weights({"a": 1, "b": 1, "c": 1}).values()), 100)

    def test_non_positive_sources_are_dropped(self):
        self.assertEqual(_normalize_weights({"a": 10, "b": 0, "c": -5}), {"a": 100})

    def test_empty_input_stays_empty_rather_than_becoming_a_default(self):
        self.assertEqual(_normalize_weights({}), {})


class TallyTests(TestCase):
    def setUp(self):
        self.organization = make_organization()
        self.enterContext(tenant_database_unit_if_unbound(self.organization.pk, using=current_tenant_db_alias()))
        self.user = make_member(organization=self.organization)
        self.profile = make_profile(organization=self.organization)

    def _session(self):
        return create_trainer_session(
            organization=self.organization,
            context_profile=self.profile,
            created_by=self.user,
            weighting_variants=[COMPANY_HEAVY],
        )

    def test_a_win_is_attributed_to_the_chosen_candidates_variant(self):
        session = self._session()
        comparison = bulk_create_comparisons(
            session=session,
            rows=[
                {
                    "assigned_to": self.user,
                    "candidate_a": {"body": "A", "variant_key": "company_story_heavy"},
                    "candidate_b": {"body": "B", "variant_key": "baseline"},
                }
            ],
        )[0]
        comparison.choice = TrainerComparison.Choice.A
        comparison.save(update_fields=["choice", "updated_at"])

        self.assertEqual(tally_variant_wins(session), {"company_story_heavy": 1})

    def test_neither_contributes_no_win(self):
        session = self._session()
        comparison = bulk_create_comparisons(
            session=session,
            rows=[
                {
                    "assigned_to": self.user,
                    "candidate_a": {"body": "A", "variant_key": "company_story_heavy"},
                    "candidate_b": {"body": "B", "variant_key": "baseline"},
                }
            ],
        )[0]
        comparison.choice = TrainerComparison.Choice.NEITHER
        comparison.save(update_fields=["choice", "updated_at"])

        self.assertEqual(tally_variant_wins(session), {})


class ApplyTests(TestCase):
    def setUp(self):
        self.organization = make_organization()
        self.enterContext(tenant_database_unit_if_unbound(self.organization.pk, using=current_tenant_db_alias()))
        self.user = make_member(organization=self.organization)
        self.profile = make_profile(organization=self.organization, name="Apply Weights Profile")

    def _decided_session(self, *, variant=COMPANY_HEAVY, choice=TrainerComparison.Choice.A):
        session = create_trainer_session(
            organization=self.organization,
            context_profile=self.profile,
            created_by=self.user,
            weighting_variants=[variant],
        )
        comparison = bulk_create_comparisons(
            session=session,
            rows=[
                {
                    "assigned_to": self.user,
                    "candidate_a": {"body": "A", "variant_key": variant["variant_key"]},
                    "candidate_b": {"body": "B", "variant_key": "baseline"},
                }
            ],
        )[0]
        comparison.choice = choice
        comparison.prescreen_status = TrainerComparison.PrescreenStatus.PASSED
        comparison.save()
        return session

    def test_apply_writes_weights_and_provenance_to_the_profile(self):
        session = self._decided_session()

        result = apply_learned_preferences_to_context_profile(
            session=session, applied_by=self.user
        )

        self.assertTrue(result["applied"])
        self.assertEqual(result["winning_variant_key"], "company_story_heavy")
        self.profile.refresh_from_db()
        self.assertEqual(
            self.profile.source_overrides["data_source_weights"],
            {"company_research": 80, "prospect_research": 20},
        )
        calibration = self.profile.source_overrides["trainer_calibration"]
        self.assertEqual(calibration["session_id"], str(session.id))
        self.assertEqual(calibration["variant_win_counts"], {"company_story_heavy": 1})
        self.assertEqual(
            self.profile.source_overrides["trainer_review_status"], "pending_admin_review"
        )
        session.refresh_from_db()
        self.assertEqual(session.status, TrainerSession.Status.APPLIED)
        self.assertIsNotNone(session.applied_at)

    def test_apply_appends_one_audit_event(self):
        session = self._decided_session()
        apply_learned_preferences_to_context_profile(session=session, applied_by=self.user)

        self.profile.refresh_from_db()
        log = self.profile.metadata["trainer_audit_log"]
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["event_type"], "preferences_applied")
        self.assertEqual(log[0]["session_id"], str(session.id))

    def test_a_learned_preference_nudges_the_applied_weights(self):
        AIPreference.objects.create(
            organization=self.organization,
            user=self.user,
            category="length",
            preference_key="preferred_word_count",
            preference_value={"preference": "detailed"},
            is_active=True,
        )
        session = self._decided_session()

        result = apply_learned_preferences_to_context_profile(
            session=session, applied_by=self.user
        )

        nudges = PREFERENCE_WEIGHT_NUDGES["length"]["detailed"]
        self.assertTrue(nudges["company_research"] > 0)
        weights = result["data_source_weights"]
        self.assertGreater(
            weights["company_research"], weights["prospect_research"]
        )
        self.assertEqual(sum(weights.values()), 100)

    def test_a_rejected_preference_does_not_nudge(self):
        AIPreference.objects.create(
            organization=self.organization,
            user=self.user,
            category="length",
            preference_key="preferred_word_count",
            preference_value={"preference": "detailed"},
            is_active=True,
            is_user_rejected=True,
        )
        session = self._decided_session()

        result = apply_learned_preferences_to_context_profile(
            session=session, applied_by=self.user
        )

        self.assertEqual(
            result["data_source_weights"],
            {"company_research": 80, "prospect_research": 20},
        )

    def test_apply_refuses_a_session_with_pending_comparisons(self):
        session = create_trainer_session(
            organization=self.organization,
            context_profile=self.profile,
            created_by=self.user,
            weighting_variants=[COMPANY_HEAVY],
        )
        bulk_create_comparisons(
            session=session,
            rows=[
                {
                    "assigned_to": self.user,
                    "candidate_a": {"body": "A", "variant_key": "company_story_heavy"},
                    "candidate_b": {"body": "B", "variant_key": "baseline"},
                }
            ],
        )

        result = apply_learned_preferences_to_context_profile(session=session)

        self.assertEqual(result, {"applied": False, "reason": "comparisons_pending"})
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.source_overrides, {})

    def test_apply_refuses_when_every_choice_was_neither(self):
        session = self._decided_session(choice=TrainerComparison.Choice.NEITHER)
        ready, reason = session_ready_to_apply(session)

        self.assertFalse(ready)
        self.assertEqual(reason, "no_completed_choices")

    def test_apply_refuses_a_second_time(self):
        session = self._decided_session()
        apply_learned_preferences_to_context_profile(session=session, applied_by=self.user)

        result = apply_learned_preferences_to_context_profile(session=session)

        self.assertEqual(result, {"applied": False, "reason": "already_applied"})

    def test_apply_refuses_a_winning_variant_with_no_weights(self):
        session = self._decided_session(
            variant={
                "variant_key": "baseline",
                "label": "Current profile weights",
                "data_source_weights": {},
            }
        )

        result = apply_learned_preferences_to_context_profile(session=session)

        self.assertEqual(
            result, {"applied": False, "reason": "winning_variant_has_no_weights"}
        )


class ReviewTests(TestCase):
    def setUp(self):
        self.organization = make_organization()
        self.enterContext(tenant_database_unit_if_unbound(self.organization.pk, using=current_tenant_db_alias()))
        self.user = make_member(organization=self.organization)
        self.profile = make_profile(organization=self.organization, name="Review Profile")
        session = create_trainer_session(
            organization=self.organization,
            context_profile=self.profile,
            created_by=self.user,
            weighting_variants=[COMPANY_HEAVY],
        )
        comparison = bulk_create_comparisons(
            session=session,
            rows=[
                {
                    "assigned_to": self.user,
                    "candidate_a": {"body": "A", "variant_key": "company_story_heavy"},
                    "candidate_b": {"body": "B", "variant_key": "baseline"},
                }
            ],
        )[0]
        comparison.choice = TrainerComparison.Choice.A
        comparison.save(update_fields=["choice", "updated_at"])
        apply_learned_preferences_to_context_profile(session=session, applied_by=self.user)
        self.session = session

    def test_accept_records_the_decision_without_touching_the_weights(self):
        before = dict(
            TrainerSession.objects.get(id=self.session.id).context_profile.source_overrides
        )

        result = record_applied_weights_review(
            session=self.session,
            reviewer=self.user,
            decision="accepted",
            note="looks right",
        )

        self.assertTrue(result["recorded"])
        self.assertEqual(result["review_status"], "accepted_by_admin")
        self.profile.refresh_from_db()
        self.assertEqual(
            self.profile.source_overrides["data_source_weights"],
            before["data_source_weights"],
        )
        calibration = self.profile.source_overrides["trainer_calibration"]
        self.assertEqual(calibration["review_decision"], "accepted")
        self.assertEqual(calibration["review_note"], "looks right")
        self.assertEqual(calibration["reviewed_by_id"], self.user.id)

    def test_reject_marks_the_status_rejected_and_keeps_the_weights(self):
        result = record_applied_weights_review(
            session=self.session, reviewer=self.user, decision="rejected"
        )

        self.assertEqual(result["review_status"], "rejected_by_admin")
        self.profile.refresh_from_db()
        self.assertEqual(
            self.profile.source_overrides["data_source_weights"],
            {"company_research": 80, "prospect_research": 20},
        )

    def test_an_unknown_decision_is_refused(self):
        result = record_applied_weights_review(
            session=self.session, reviewer=self.user, decision="maybe"
        )

        self.assertEqual(result, {"recorded": False, "reason": "invalid_decision"})

    def test_a_session_that_was_never_applied_cannot_be_reviewed(self):
        session = create_trainer_session(
            organization=self.organization,
            context_profile=self.profile,
            created_by=self.user,
        )

        result = record_applied_weights_review(
            session=session, reviewer=self.user, decision="accepted"
        )

        self.assertEqual(result, {"recorded": False, "reason": "session_not_applied"})


class AppliedWeightsReviewTests(TestCase):
    def test_review_is_none_until_the_session_is_applied(self):
        organization = make_organization()
        user = make_member(organization=organization)
        profile = make_profile(organization=organization)
        session = create_trainer_session(
            organization=organization, context_profile=profile, created_by=user
        )

        self.assertIsNone(build_applied_weights_review(session))


class WeightResolutionTests(TestCase):
    """The read side the generation layer consumes (``trainer.weights``)."""

    def setUp(self):
        self.organization = make_organization()
        self.enterContext(tenant_database_unit_if_unbound(self.organization.pk, using=current_tenant_db_alias()))
        self.user = make_member(organization=self.organization)
        self.profile = make_profile(organization=self.organization, name="Generation Profile")

    def _apply(self):
        session = create_trainer_session(
            organization=self.organization,
            context_profile=self.profile,
            created_by=self.user,
            weighting_variants=[COMPANY_HEAVY],
        )
        comparison = bulk_create_comparisons(
            session=session,
            rows=[
                {
                    "assigned_to": self.user,
                    "candidate_a": {"body": "A", "variant_key": "company_story_heavy"},
                    "candidate_b": {"body": "B", "variant_key": "baseline"},
                }
            ],
        )[0]
        comparison.choice = TrainerComparison.Choice.A
        comparison.save(update_fields=["choice", "updated_at"])
        apply_learned_preferences_to_context_profile(session=session, applied_by=self.user)
        return session

    def test_no_calibration_resolves_to_none_not_to_empty_weights(self):
        self.assertIsNone(resolve_trainer_data_source_weights(self.organization))

    def test_hand_written_weights_without_a_calibration_block_are_not_a_calibration(self):
        self.profile.source_overrides = {"data_source_weights": {"company_research": 60}}
        self.profile.save(update_fields=["source_overrides", "updated_at"])

        self.assertIsNone(resolve_trainer_data_source_weights(self.organization))

    def test_applied_session_is_resolved_as_the_generation_weight_config(self):
        session = self._apply()

        resolved = resolve_trainer_data_source_weights(self.organization)

        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["weight_mode"], "trainer_calibration")
        self.assertFalse(resolved["allow_ai_adjustment"])
        self.assertEqual(resolved["source"], "context_profile_trainer_calibration")
        self.assertEqual(resolved["context_profile_id"], str(self.profile.id))
        self.assertEqual(resolved["trainer_session_id"], str(session.id))
        self.assertEqual(resolved["top_priority"], "company_research")
        self.assertEqual(resolved["priority_order"][0], "company_research")
        self.assertEqual(
            resolved["weights"], {"company_research": 80, "prospect_research": 20}
        )

    def test_an_inactive_profile_is_not_resolved(self):
        self._apply()
        self.profile.is_active = False
        self.profile.save(update_fields=["is_active", "updated_at"])

        self.assertIsNone(resolve_trainer_data_source_weights(self.organization))
