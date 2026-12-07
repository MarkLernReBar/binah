"""Operator visibility: recenter runs, the audit trail, and its weight deltas.

Ported from the source's ``trainer/tests/test_operator_visibility.py``. The
assertions about the derived ``trigger``, the newest-first ordering and the
per-profile delta chain are the load-bearing ones: they are what makes the
operator screen's two panels readable instead of raw JSON.
"""

from __future__ import annotations

from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from tenancy.connection_manager import current_tenant_db_alias
from tenancy.rls import tenant_database_unit_if_unbound
from trainer.apply import apply_learned_preferences_to_context_profile
from trainer.models import TrainerComparison, TrainerSession
from trainer.operator_visibility import (
    build_preference_apply_audit_trail,
    build_recenter_runs,
    clamp_limit,
)
from trainer.scheduled_recenter import run_scheduled_recentering_for_organization
from trainer.services import bulk_create_comparisons, create_trainer_session
from trainer.tests.factories import (
    make_member,
    make_organization,
    make_profile,
    set_review_status,
)


def _apply_session(*, organization, user, profile, weights=None):
    session = create_trainer_session(
        organization=organization,
        context_profile=profile,
        created_by=user,
        weighting_variants=[
            {
                "variant_key": "company_story_heavy",
                "label": "Company story heavy",
                "data_source_weights": weights or {"company_research": 80, "prospect_research": 20},
            }
        ],
    )
    comparison = bulk_create_comparisons(
        session=session,
        rows=[
            {
                "assigned_to": user,
                "candidate_a": {"body": "A", "variant_key": "company_story_heavy"},
                "candidate_b": {"body": "B", "variant_key": "baseline"},
            }
        ],
    )[0]
    comparison.choice = TrainerComparison.Choice.A
    comparison.save(update_fields=["choice", "updated_at"])
    apply_learned_preferences_to_context_profile(session=session, applied_by=user)
    return session


class ClampLimitTests(TestCase):
    def test_missing_limit_uses_the_default(self):
        self.assertEqual(clamp_limit(None), 25)

    def test_the_bounds_are_enforced_in_both_directions(self):
        self.assertEqual(clamp_limit(0), 1)
        self.assertEqual(clamp_limit(10_000), 100)
        self.assertEqual(clamp_limit(42), 42)


class RecenterRunTests(TestCase):
    def setUp(self):
        self.organization = make_organization()
        self.user = make_member(organization=self.organization)
        self.profile = make_profile(
            organization=self.organization, name="Visibility Profile", is_default=True
        )
        self.applied = _apply_session(
            organization=self.organization, user=self.user, profile=self.profile
        )
        set_review_status(self.profile, "accepted_by_admin")

    def test_scheduled_and_manual_runs_are_listed_newest_first_with_a_derived_trigger(self):
        scheduled = run_scheduled_recentering_for_organization(
            organization=self.organization, interval_days=30
        )
        self.assertEqual(scheduled["created_count"], 1)
        scheduled_session_id = scheduled["created"][0]["recenter_session_id"]

        client = APIClient()
        client.force_login(self.user)
        manual_response = client.post(
            reverse("trainer:session-recenter", kwargs={"session_id": self.applied.id})
        )
        self.assertEqual(manual_response.status_code, 201)
        manual_session_id = manual_response.json()["recenter_session_id"]

        payload = client.get(reverse("trainer:recenter-runs")).json()

        self.assertEqual(payload["count"], 2)
        runs_by_id = {run["session_id"]: run for run in payload["runs"]}

        scheduled_run = runs_by_id[scheduled_session_id]
        self.assertEqual(scheduled_run["trigger"], "scheduled")
        self.assertEqual(scheduled_run["context_profile_id"], str(self.profile.id))
        self.assertEqual(scheduled_run["context_profile_name"], "Visibility Profile")
        self.assertEqual(scheduled_run["status"], TrainerSession.Status.GENERATING)
        self.assertEqual(scheduled_run["review_status"], "accepted_by_admin")
        self.assertEqual(scheduled_run["source_session_id"], str(self.applied.id))
        self.assertTrue(scheduled_run["created_at"])
        self.assertIsNone(scheduled_run["applied_at"])

        manual_run = runs_by_id[manual_session_id]
        self.assertEqual(manual_run["trigger"], "manual")
        self.assertEqual(manual_run["source_session_id"], str(self.applied.id))

        # Newest first.
        self.assertEqual(payload["runs"][0]["session_id"], manual_session_id)

    def test_a_session_with_no_creator_is_a_scheduled_run_even_without_an_audit_event(self):
        """The derived trigger has two arms; the second one alone must be enough."""

        session = create_trainer_session(
            organization=self.organization,
            context_profile=self.profile,
            created_by=None,
            purpose=TrainerSession.Purpose.RECENTERING,
            weighting_variants=[],
        )

        with tenant_database_unit_if_unbound(self.organization.pk, using=current_tenant_db_alias()):
            runs = build_recenter_runs(organization=self.organization)

        self.assertEqual([run["session_id"] for run in runs], [str(session.id)])
        self.assertEqual(runs[0]["trigger"], "scheduled")

    def test_another_tenants_runs_are_invisible(self):
        run_scheduled_recentering_for_organization(organization=self.organization)

        other_org = make_organization()
        other_user = make_member(organization=other_org)
        client = APIClient()
        client.force_login(other_user)

        self.assertEqual(
            client.get(reverse("trainer:recenter-runs")).json(), {"runs": [], "count": 0}
        )


class AuditTrailTests(TestCase):
    def setUp(self):
        self.organization = make_organization()
        self.user = make_member(organization=self.organization)
        self.profile = make_profile(
            organization=self.organization, name="Audit Profile", is_default=True
        )
        self.first = _apply_session(
            organization=self.organization,
            user=self.user,
            profile=self.profile,
            weights={"company_research": 80, "prospect_research": 20},
        )
        self.second = _apply_session(
            organization=self.organization,
            user=self.user,
            profile=self.profile,
            weights={"company_research": 50, "case_studies": 50},
        )
        set_review_status(self.profile, "accepted_by_admin")
        self.scheduled = run_scheduled_recentering_for_organization(
            organization=self.organization, interval_days=30
        )

    def test_events_are_typed_ordered_and_summarized_with_deltas(self):
        client = APIClient()
        client.force_login(self.user)

        payload = client.get(reverse("trainer:audit-trail")).json()

        self.assertEqual(payload["count"], 3)
        events = payload["events"]
        self.assertEqual(
            [event["event_type"] for event in events],
            ["scheduled_recenter_created", "preferences_applied", "preferences_applied"],
        )
        for event in events:
            self.assertEqual(event["context_profile_id"], str(self.profile.id))
            self.assertEqual(event["context_profile_name"], "Audit Profile")
            self.assertTrue(event["recorded_at"])
            self.assertEqual(event["review_status"], "accepted_by_admin")

        recenter_event = events[0]
        self.assertEqual(
            recenter_event["session_id"], self.scheduled["created"][0]["recenter_session_id"]
        )
        self.assertEqual(
            recenter_event["summary"], "Scheduled re-centering session created (every 30 days)"
        )
        self.assertEqual(recenter_event["details"]["interval_days"], 30)
        self.assertEqual(recenter_event["details"]["source_session_id"], str(self.second.id))
        self.assertEqual(recenter_event["details"]["weight_deltas"], {})

        second_apply = events[1]
        self.assertEqual(second_apply["session_id"], str(self.second.id))
        self.assertEqual(
            second_apply["details"]["winning_variant_key"], "company_story_heavy"
        )
        self.assertEqual(
            second_apply["details"]["data_source_weights"],
            {"company_research": 50, "case_studies": 50},
        )
        # Compared with the PREVIOUS apply on the same profile, not with the
        # profile's current weights and not with another profile's.
        self.assertEqual(
            second_apply["details"]["weight_deltas"],
            {"company_research": -30, "case_studies": 50, "prospect_research": -20},
        )
        self.assertIn("Trainer preferences applied", second_apply["summary"])
        self.assertIn('winning variant "Company Story Heavy"', second_apply["summary"])
        self.assertIn("Company Research 50% (-30)", second_apply["summary"])
        self.assertIn("Case Studies 50% (+50)", second_apply["summary"])

        first_apply = events[2]
        self.assertEqual(first_apply["session_id"], str(self.first.id))
        self.assertEqual(first_apply["details"]["weight_deltas"], {})
        self.assertIn("Company Research 80%", first_apply["summary"])
        self.assertIn("Prospect Research 20%", first_apply["summary"])

    def test_a_bad_limit_is_a_400_and_a_good_one_is_honored(self):
        client = APIClient()
        client.force_login(self.user)

        bad = client.get(reverse("trainer:audit-trail"), {"limit": "not-a-number"})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.json(), {"error": "limit must be an integer"})

        self.assertEqual(
            client.get(reverse("trainer:audit-trail"), {"limit": 1}).json()["count"], 1
        )

    def test_the_audit_trail_is_org_scoped(self):
        other_org = make_organization()
        other_user = make_member(organization=other_org)
        client = APIClient()
        client.force_login(other_user)

        self.assertEqual(
            client.get(reverse("trainer:audit-trail")).json(), {"events": [], "count": 0}
        )

    def test_the_read_model_matches_the_endpoint(self):
        with tenant_database_unit_if_unbound(self.organization.pk, using=current_tenant_db_alias()):
            events = build_preference_apply_audit_trail(organization=self.organization, limit=100)

        self.assertEqual(len(events), 3)
        self.assertEqual(events[0]["event_type"], "scheduled_recenter_created")
