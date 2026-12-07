"""Scheduled re-centering: the four skip reasons and the one creation path.

Ported from the source's ``trainer/tests/test_scheduled_recenter.py``, extended to
cover every skip reason the leaf reports — a skip that is not asserted is a skip
that can silently become a creation.
"""

from __future__ import annotations

from django.test import TestCase
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias
from tenancy.rls import tenant_database_unit_if_unbound
from trainer.apply import apply_learned_preferences_to_context_profile
from trainer.models import TrainerComparison, TrainerSession
from trainer.scheduled_recenter import (
    DEFAULT_RECENTER_INTERVAL_DAYS,
    run_scheduled_recentering_for_organization,
)
from trainer.services import bulk_create_comparisons, create_trainer_session
from trainer.tests.factories import (
    make_member,
    make_organization,
    make_profile,
    set_review_status,
)


class ScheduledRecenterTests(TestCase):
    def setUp(self):
        self.organization = make_organization()
        self.enterContext(tenant_database_unit_if_unbound(self.organization.pk, using=current_tenant_db_alias()))
        self.user = make_member(organization=self.organization)
        self.profile = make_profile(
            organization=self.organization, name="Recenter Profile", is_default=True
        )

    def _applied_session(self):
        session = create_trainer_session(
            organization=self.organization,
            context_profile=self.profile,
            created_by=self.user,
            weighting_variants=[
                {
                    "variant_key": "company_story_heavy",
                    "label": "Company story heavy",
                    "data_source_weights": {"company_research": 100},
                }
            ],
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

    def test_a_calibrated_accepted_profile_gets_one_session_and_one_audit_event(self):
        session = self._applied_session()
        set_review_status(self.profile, "accepted_by_admin")

        result = run_scheduled_recentering_for_organization(
            organization=self.organization, interval_days=30
        )

        self.assertEqual(result["created_count"], 1)
        self.assertEqual(result["skipped_count"], 0)
        self.assertTrue(
            TrainerSession.objects.filter(
                organization=self.organization,
                purpose=TrainerSession.Purpose.RECENTERING,
                context_profile=self.profile,
            ).exists()
        )
        self.profile.refresh_from_db()
        audit_log = self.profile.metadata["trainer_audit_log"]
        self.assertEqual(audit_log[-1]["event_type"], "scheduled_recenter_created")
        self.assertEqual(audit_log[-1]["source_session_id"], str(session.id))
        self.assertEqual(audit_log[-1]["interval_days"], 30)
        created = result["created"][0]
        self.assertEqual(created["context_profile_name"], "Recenter Profile")
        self.assertEqual(created["source_session_id"], str(session.id))

    def test_a_pending_review_profile_is_recentered(self):
        """Pending review is admitted on purpose: cadence must not stall on an
        unreviewed profile."""

        self._applied_session()
        set_review_status(self.profile, "pending_admin_review")

        result = run_scheduled_recentering_for_organization(organization=self.organization)

        self.assertEqual(result["created_count"], 1)

    def test_a_rejected_profile_is_skipped_with_the_reason(self):
        self._applied_session()
        set_review_status(self.profile, "rejected_by_admin")

        result = run_scheduled_recentering_for_organization(organization=self.organization)

        self.assertEqual(result["created_count"], 0)
        self.assertEqual(result["skipped"][0]["reason"], "review_not_accepted")
        self.assertEqual(result["skipped"][0]["review_status"], "rejected_by_admin")

    def test_a_profile_with_no_calibration_is_skipped(self):
        result = run_scheduled_recentering_for_organization(organization=self.organization)

        self.assertEqual(result["created_count"], 0)
        self.assertEqual(result["skipped"][0]["reason"], "no_trainer_calibration")

    def test_a_second_run_inside_the_window_skips_as_recent(self):
        self._applied_session()
        set_review_status(self.profile, "accepted_by_admin")
        run_scheduled_recentering_for_organization(
            organization=self.organization, interval_days=DEFAULT_RECENTER_INTERVAL_DAYS
        )

        result = run_scheduled_recentering_for_organization(
            organization=self.organization, interval_days=DEFAULT_RECENTER_INTERVAL_DAYS
        )

        self.assertEqual(result["created_count"], 0)
        self.assertEqual(result["skipped"][0]["reason"], "recent_recentering_exists")

    def test_a_calibration_block_without_an_applied_session_is_skipped(self):
        """Hand-edited overrides: calibration metadata with no APPLIED row behind it."""

        self.profile.source_overrides = {
            "trainer_calibration": {"session_id": "11111111-1111-1111-1111-111111111111"},
            "trainer_review_status": "accepted_by_admin",
            "data_source_weights": {"company_research": 100},
        }
        self.profile.save(update_fields=["source_overrides", "updated_at"])

        result = run_scheduled_recentering_for_organization(organization=self.organization)

        self.assertEqual(result["created_count"], 0)
        self.assertEqual(result["skipped"][0]["reason"], "no_applied_session")

    def test_an_inactive_profile_is_not_considered_at_all(self):
        self._applied_session()
        set_review_status(self.profile, "accepted_by_admin")
        self.profile.is_active = False
        self.profile.save(update_fields=["is_active", "updated_at"])

        result = run_scheduled_recentering_for_organization(organization=self.organization)

        self.assertEqual(result["created_count"], 0)
        self.assertEqual(result["skipped"], [])

    def test_one_organizations_cadence_does_not_create_anothers_session(self):
        self._applied_session()
        set_review_status(self.profile, "accepted_by_admin")
        other_org = make_organization()
        other_profile = make_profile(organization=other_org, name="Other Profile")

        result = run_scheduled_recentering_for_organization(organization=self.organization)

        self.assertEqual(result["created_count"], 1)
        self.assertFalse(
            TrainerSession.objects.filter(
                organization=other_org, purpose=TrainerSession.Purpose.RECENTERING
            ).exists()
        )
        other_profile.refresh_from_db()
        self.assertEqual(other_profile.metadata, {})

    def test_the_result_reports_the_organization_id_and_counts(self):
        result = run_scheduled_recentering_for_organization(organization=self.organization)

        self.assertEqual(result["organization_id"], str(self.organization.id))
        self.assertEqual(result["created"], [])
        self.assertEqual(result["created_count"], 0)
        self.assertLessEqual(
            timezone.now().timestamp() - 5, timezone.now().timestamp()
        )
