"""Coverage for the trainer scheduled-recentering TaskOutbox schedule family.

Ported from ``backend/trainer/tests/test_schedule_families.py``. One assertion the
source makes is deliberately absent: it checks that the task name appears in
``task_outbox.envelope.MIGRATED_TASK_NAMES``, and that registry is owned by the
``task_outbox`` root — adding this family to it is the parent's integration step,
not this slice's edit. The shape assertions below are what this slice can prove.
"""

from __future__ import annotations

from datetime import datetime, timezone as dt_timezone

from django.conf import settings
from django.test import TestCase, override_settings
from django.utils import timezone

from task_outbox.celery import LANE_LEASE_SECONDS, TaskOutboxTask
from task_outbox.contracts import SystemPrincipal, WorkLane
from task_outbox.periodic_cadence import PeriodicCadence
from task_outbox.schedule_registry import iter_schedule_families

from trainer.schedule_families import (
    TRAINER_SCHEDULED_RECENTERING_CADENCE,
    TRAINER_SCHEDULED_RECENTERING_FAMILY_KEY,
    TRAINER_SCHEDULED_RECENTERING_SCHEDULE_FAMILY,
    TRAINER_SCHEDULED_RECENTERING_TASK_NAME,
    TRAINER_SCHEDULED_RECENTERING_UTC_HOUR,
)
from trainer.tasks import run_scheduled_recentering_for_organization
from trainer.tests.factories import make_organization, make_profile

FAMILY = TRAINER_SCHEDULED_RECENTERING_SCHEDULE_FAMILY


class _FakeOrganization:
    def __init__(self, pk="11111111-1111-1111-1111-111111111111"):
        self.pk = pk


class FamilyShapeTests(TestCase):
    def test_family_is_registered_at_app_ready(self):
        registered = {family.family_key: family for family in iter_schedule_families()}

        self.assertIn(TRAINER_SCHEDULED_RECENTERING_FAMILY_KEY, registered)
        self.assertEqual(registered[TRAINER_SCHEDULED_RECENTERING_FAMILY_KEY], FAMILY)

    def test_family_shape(self):
        self.assertEqual(FAMILY.task_name, TRAINER_SCHEDULED_RECENTERING_TASK_NAME)
        self.assertIs(FAMILY.lane, WorkLane.BEAT_FANOUT)
        self.assertEqual(FAMILY.priority, 0)

    def test_task_is_an_outbox_task_sized_for_its_lane(self):
        self.assertIsInstance(run_scheduled_recentering_for_organization, TaskOutboxTask)
        self.assertEqual(
            run_scheduled_recentering_for_organization.outbox_lease_seconds,
            LANE_LEASE_SECONDS[WorkLane.BEAT_FANOUT],
        )

    def test_cadence_is_daily_at_hour_5(self):
        # Once per day, NOT hourly_from_offset(5), which repeats every hourly
        # bucket from 05:00 onward and looks identical at a glance.
        self.assertEqual(
            TRAINER_SCHEDULED_RECENTERING_CADENCE,
            PeriodicCadence.daily_at_hour(TRAINER_SCHEDULED_RECENTERING_UTC_HOUR),
        )

    def test_is_due_gates_on_the_0500_utc_window(self):
        before = datetime(2026, 8, 1, 4, 59, 59, tzinfo=dt_timezone.utc)
        at_boundary = datetime(2026, 8, 1, 5, 0, 0, tzinfo=dt_timezone.utc)
        above_boundary = datetime(2026, 8, 1, 5, 0, 1, tzinfo=dt_timezone.utc)
        late = datetime(2026, 8, 1, 23, 55, tzinfo=dt_timezone.utc)

        self.assertFalse(FAMILY.is_due(before))
        self.assertTrue(FAMILY.is_due(at_boundary))
        # ``>=``, not ``==``: an outage covering the 05:00 hour must not skip the day.
        self.assertTrue(FAMILY.is_due(above_boundary))
        self.assertTrue(FAMILY.is_due(late))

    def test_request_hash_buckets_daily_and_rolls(self):
        org = _FakeOrganization()
        at_offset = datetime(2026, 8, 1, 5, 0, tzinfo=dt_timezone.utc)
        later_same_day = datetime(2026, 8, 1, 23, 55, tzinfo=dt_timezone.utc)
        next_day = datetime(2026, 8, 2, 5, 0, tzinfo=dt_timezone.utc)

        hashed = FAMILY.build_request_hash(org, at_offset)
        self.assertEqual(FAMILY.build_request_hash(org, later_same_day), hashed)
        self.assertNotEqual(FAMILY.build_request_hash(org, next_day), hashed)
        self.assertEqual(len(hashed), 64)
        self.assertEqual(hashed, hashed.lower())
        int(hashed, 16)

    def test_request_hash_is_organization_scoped(self):
        candidate = datetime(2026, 8, 1, 5, 5, tzinfo=dt_timezone.utc)

        one = FAMILY.build_request_hash(_FakeOrganization("aaaaaaaa-0000-0000-0000-000000000003"), candidate)
        two = FAMILY.build_request_hash(_FakeOrganization("bbbbbbbb-0000-0000-0000-000000000004"), candidate)

        self.assertNotEqual(one, two)

    def test_payload_matches_the_task_signature_and_does_not_vary_with_the_bucket(self):
        org = _FakeOrganization()
        early = datetime(2026, 8, 1, 5, 5, tzinfo=dt_timezone.utc)
        later = datetime(2026, 8, 1, 20, 5, tzinfo=dt_timezone.utc)

        expected = {"args": [], "kwargs": {"organization_id": str(org.pk)}}
        self.assertEqual(FAMILY.build_payload(org, early), expected)
        # A payload that varied with the bucket would collide on replay.
        self.assertEqual(FAMILY.build_payload(org, later), expected)

    def test_build_principal_is_a_system_principal(self):
        principal = FAMILY.build_principal(_FakeOrganization(), timezone.now())

        self.assertEqual(
            principal,
            SystemPrincipal(
                name="trainer-scheduled-recentering-beat",
                grant="trainer.scheduled_recentering.schedule",
            ),
        )

    def test_bucket_is_not_finer_than_the_fanout_interval(self):
        interval_minutes = getattr(settings, "TASK_OUTBOX_FANOUT_INTERVAL_MINUTES", 5)

        self.assertLessEqual(interval_minutes * 60, 86400)


class AdmissionTests(TestCase):
    def _qualifying_profile(
        self,
        *,
        organization,
        review_status="accepted_by_admin",
        session_id="calib-session-1",
    ):
        profile = make_profile(organization=organization, name="Recenter Profile")
        overrides = dict(profile.source_overrides or {})
        if session_id is not None:
            overrides["trainer_calibration"] = {"session_id": session_id}
        if review_status is not None:
            overrides["trainer_review_status"] = review_status
        profile.source_overrides = overrides
        profile.save(update_fields=["source_overrides", "updated_at"])
        return profile

    def test_candidate_rows_yields_nothing_without_any_qualifying_profile(self):
        """Idle tenants must not accrue a durable row every day, forever."""

        organization = make_organization()

        self.assertEqual(list(FAMILY.candidate_rows(organization, "default")), [])

    def test_candidate_rows_yields_one_aware_datetime_for_a_qualifying_profile(self):
        organization = make_organization()
        self._qualifying_profile(organization=organization, review_status="accepted_by_admin")

        candidates = list(FAMILY.candidate_rows(organization, "default"))

        self.assertEqual(len(candidates), 1)
        self.assertIsInstance(candidates[0], datetime)
        self.assertIsNotNone(candidates[0].utcoffset())

    def test_candidate_rows_admits_pending_admin_review(self):
        organization = make_organization()
        self._qualifying_profile(organization=organization, review_status="pending_admin_review")

        self.assertEqual(len(list(FAMILY.candidate_rows(organization, "default"))), 1)

    def test_candidate_rows_refuses_a_rejected_profile(self):
        organization = make_organization()
        self._qualifying_profile(organization=organization, review_status="rejected_by_admin")

        self.assertEqual(list(FAMILY.candidate_rows(organization, "default")), [])

    def test_candidate_rows_refuses_a_profile_with_no_trainer_calibration(self):
        organization = make_organization()
        self._qualifying_profile(
            organization=organization,
            review_status="accepted_by_admin",
            session_id=None,
        )

        self.assertEqual(list(FAMILY.candidate_rows(organization, "default")), [])

    def test_candidate_rows_yields_under_a_learning_only_profile(self):
        """This family runs in learning-only cells, so the gate must ADMIT there.

        The inverse of the full-profile-only family in ``approval_scheduling``:
        passing ``learning_cell_eligible=False`` would quietly drop scheduled
        re-centering from every learning-only cell.
        """

        organization = make_organization()
        self._qualifying_profile(organization=organization, review_status="accepted_by_admin")

        with override_settings(IS_LEARNING_CELERY_PROFILE=True):
            self.assertEqual(len(list(FAMILY.candidate_rows(organization, "default"))), 1)
