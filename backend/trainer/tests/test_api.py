"""The trainer HTTP surface: membership, tenant isolation, CSRF, and the pick flow.

Every arm here goes through the real DRF stack and the real middleware order
(see ``learning_support/tests/binah_learning_test_settings.py``), because the two
properties that matter — "only an active member of THIS tenant may act" and
"a write needs the CSRF token" — are properties of that stack, not of the view
functions in isolation.
"""

from __future__ import annotations

import uuid

from django.test import Client, TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from learning_support.models import ContentEdit
from learning_support.sequences import register_calibration_sequence_resolver
from trainer.models import TrainerComparison, TrainerSession
from trainer.services import (
    approve_session_for_client_review,
    bulk_create_comparisons,
    create_trainer_session,
)
from trainer.tests.factories import make_member, make_organization, make_profile
from users.models import Membership

COMPANY_HEAVY = {
    "variant_key": "company_story_heavy",
    "label": "Company story heavy",
    "data_source_weights": {"company_research": 80, "prospect_research": 20},
}


class _TrainerFixture(TestCase):
    def setUp(self):
        self.organization = make_organization(name="Primary")
        self.user = make_member(organization=self.organization, role="admin")
        self.profile = make_profile(organization=self.organization, name="Outbound messaging profile")
        self.other_organization = make_organization(name="Other")
        self.other_user = make_member(organization=self.other_organization, role="admin")

    def api(self, user=None) -> APIClient:
        client = APIClient()
        client.force_login(user or self.user)
        return client

    def ready_session(self, *, approved=True, passed=True):
        session = create_trainer_session(
            organization=self.organization,
            context_profile=self.profile,
            created_by=self.user,
            weighting_variants=[COMPANY_HEAVY],
        )
        session.status = TrainerSession.Status.READY
        session.save(update_fields=["status", "updated_at"])
        comparison = bulk_create_comparisons(
            session=session,
            rows=[
                {
                    "assigned_to": self.user,
                    "contact_ref": {"judge_inputs": {"step_goal": "book a meeting"}},
                    "candidate_a": {"subject": "A", "body": "A body", "variant_key": "company_story_heavy"},
                    "candidate_b": {"subject": "B", "body": "B body", "variant_key": "baseline"},
                }
            ],
        )[0]
        if passed:
            comparison.prescreen_status = TrainerComparison.PrescreenStatus.PASSED
            comparison.save(update_fields=["prescreen_status", "updated_at"])
        if approved:
            approve_session_for_client_review(session=session, approved_by=self.user)
        return session, comparison


class MembershipGateTests(_TrainerFixture):
    def test_an_anonymous_caller_is_refused(self):
        response = APIClient().get(reverse("trainer:recenter-runs"))

        # 403, not 401: this build authenticates with SessionAuthentication only,
        # and DRF answers 403 for an unauthenticated request when the authenticator
        # supplies no ``WWW-Authenticate`` challenge. Asserted as-is rather than
        # "corrected" to 401, because the status is the framework's, driven by the
        # product's global REST_FRAMEWORK setting.
        self.assertEqual(response.status_code, 403)

    def test_a_member_of_another_organization_sees_an_empty_list_not_this_tenants_rows(self):
        session, _comparison = self.ready_session()
        self.ready_session()  # a second row, same tenant

        response = self.api(self.other_user).get(reverse("trainer:session-list"))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        # Empty, and the envelope's scope is the only thing the actor learns: no
        # title, no profile name, no id of the other tenant's work.
        self.assertEqual(payload["sessions"], [])
        self.assertEqual(payload["count"], 0)
        self.assertEqual(payload["scope"], "organization")
        self.assertTrue(
            TrainerSession.all_objects.filter(organization=self.organization).exists()
        )
        self.assertFalse(
            TrainerSession.all_objects.filter(organization=self.other_organization).exists()
        )

    def test_a_profile_without_an_active_membership_row_is_refused(self):
        """The role authority is ``Membership`` only; a profile alone confers nothing."""

        Membership.all_objects.filter(user=self.user).update(is_active=False)

        response = self.api(self.user).get(reverse("trainer:recenter-runs"))

        self.assertEqual(response.status_code, 403)

    def test_another_tenants_session_id_is_a_404_not_a_403(self):
        session, comparison = self.ready_session()

        detail = self.api(self.other_user).get(
            reverse("trainer:session-detail", kwargs={"session_id": session.id})
        )
        pick = self.api(self.other_user).post(
            reverse(
                "trainer:comparison-pick",
                kwargs={"session_id": session.id, "comparison_id": comparison.id},
            ),
            {"choice": "a"},
            format="json",
        )

        # 404 both ways: a foreign tenant must not learn which ids exist.
        self.assertEqual(detail.status_code, 404)
        self.assertEqual(pick.status_code, 404)

    def test_a_viewer_may_read_and_may_not_write(self):
        viewer = make_member(organization=self.organization, role="viewer")
        session, comparison = self.ready_session()

        read = self.api(viewer).get(reverse("trainer:recenter-runs"))
        write = self.api(viewer).post(
            reverse("trainer:session-apply", kwargs={"session_id": session.id})
        )

        self.assertEqual(read.status_code, 200)
        self.assertEqual(write.status_code, 403)


class SessionListTests(_TrainerFixture):
    def test_a_member_lists_only_sessions_they_have_comparisons_in(self):
        # A plain member, because an ADMINISTRATOR's list is the organization's
        # (that is what makes the authoring workflow reachable); see
        # ``test_authoring.py`` for the admin-scope case.
        member = make_member(organization=self.organization, role="user")
        session, _comparison = self.ready_session()
        member_comparison = session.comparisons.get()
        member_comparison.assigned_to = member
        member_comparison.save(update_fields=["assigned_to", "updated_at"])
        colleague = make_member(organization=self.organization, role="admin")
        other_session = create_trainer_session(
            organization=self.organization,
            context_profile=self.profile,
            created_by=colleague,
        )
        bulk_create_comparisons(
            session=other_session,
            rows=[
                {
                    "assigned_to": colleague,
                    "candidate_a": {"body": "A"},
                    "candidate_b": {"body": "B"},
                }
            ],
        )

        payload = self.api(member).get(reverse("trainer:session-list")).json()

        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["scope"], "assigned")
        self.assertEqual(payload["sessions"][0]["id"], str(session.id))
        self.assertEqual(
            payload["sessions"][0]["context_profile_name"], "Outbound messaging profile"
        )
        self.assertEqual(payload["sessions"][0]["comparisons_total"], 1)


class SessionDetailTests(_TrainerFixture):
    def test_detail_reports_the_next_pair_and_the_prescreen_summary(self):
        session, comparison = self.ready_session()

        payload = self.api().get(
            reverse("trainer:session-detail", kwargs={"session_id": session.id})
        ).json()

        self.assertEqual(payload["id"], str(session.id))
        self.assertEqual(payload["status"], TrainerSession.Status.READY)
        self.assertEqual(payload["context_profile_name"], "Outbound messaging profile")
        self.assertTrue(payload["operator_approved"])
        self.assertEqual(payload["comparisons_total"], 1)
        self.assertEqual(payload["comparisons_pending"], 1)
        self.assertEqual(payload["next_comparison"]["id"], str(comparison.id))
        self.assertEqual(payload["next_comparison"]["prescreen_status"], "passed")
        self.assertIsNone(payload["applied_weights_review"])

    def test_detail_does_not_offer_a_pair_that_has_not_passed_prescreen(self):
        session, _comparison = self.ready_session(passed=False)

        payload = self.api().get(
            reverse("trainer:session-detail", kwargs={"session_id": session.id})
        ).json()

        self.assertIsNone(payload["next_comparison"])


class PickTests(_TrainerFixture):
    def _pick_url(self, session, comparison):
        return reverse(
            "trainer:comparison-pick",
            kwargs={"session_id": session.id, "comparison_id": comparison.id},
        )

    def test_an_invalid_choice_is_a_400(self):
        session, comparison = self.ready_session()

        response = self.api().post(self._pick_url(session, comparison), {"choice": "c"})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "choice must be one of: a, b, neither"})

    def test_an_unapproved_session_cannot_be_decided(self):
        session, comparison = self.ready_session(approved=False)

        response = self.api().post(self._pick_url(session, comparison), {"choice": "a"})

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"error": "trainer_session_not_operator_approved"})

    def test_a_pair_that_has_not_passed_prescreen_cannot_be_decided(self):
        session, comparison = self.ready_session(passed=False)

        response = self.api().post(self._pick_url(session, comparison), {"choice": "a"})

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "comparison_prescreen_not_passed")
        self.assertEqual(response.json()["prescreen_status"], "pending")

    def test_the_last_pick_applies_the_session_and_returns_the_weights(self):
        session, comparison = self.ready_session()

        response = self.api().post(self._pick_url(session, comparison), {"choice": "a"})

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["comparison"]["choice"], "a")
        self.assertEqual(payload["comparisons_pending"], 0)
        self.assertEqual(payload["session_status"], TrainerSession.Status.APPLIED)
        self.assertTrue(payload["apply"]["applied"])
        self.assertEqual(payload["apply"]["winning_variant_key"], "company_story_heavy")
        self.profile.refresh_from_db()
        self.assertEqual(
            self.profile.source_overrides["data_source_weights"],
            {"company_research": 80, "prospect_research": 20},
        )

    def test_replaying_a_pick_keeps_its_edit_and_final_decision(self):
        session, comparison = self.ready_session()
        customer = self.api()
        url = self._pick_url(session, comparison)
        data = {"choice": "a", "edit_text": "Brief"}
        first = customer.post(url, data).json()
        replay = customer.post(url, data)
        changed = customer.post(url, {"choice": "b"})
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertEqual(replay.json()["ingestion"]["content_edit_id"], first["ingestion"]["content_edit_id"])
        self.assertEqual(replay.json()["ingestion"]["reason"], "already_ingested")
        self.assertEqual(changed.status_code, 409)
        comparison.refresh_from_db()
        self.assertEqual((comparison.choice, comparison.edit_text), ("a", "Brief"))

    def test_the_pick_response_reports_the_ingestion_outcome(self):
        session, comparison = self.ready_session()

        payload = self.api().post(
            self._pick_url(session, comparison), {"choice": "a", "edit_text": "Operator tweak"}
        ).json()

        self.assertTrue(payload["ingestion"]["ingested"])
        edit = ContentEdit.all_objects.get(organization=self.organization, pk=payload["ingestion"]["content_edit_id"])
        self.assertTrue(edit.is_processed)
        self.assertIsNone(edit.sequence_id)

    def test_with_a_resolver_registered_the_pick_ingests_the_edit(self):
        sequence_id = str(uuid.uuid4())
        self.addCleanup(register_calibration_sequence_resolver(lambda organization: sequence_id))
        session, comparison = self.ready_session()

        payload = self.api().post(
            self._pick_url(session, comparison), {"choice": "a", "edit_text": "Operator tweak"}
        ).json()

        self.assertTrue(payload["ingestion"]["ingested"])
        self.assertEqual(ContentEdit.all_objects.filter(organization=self.organization).count(), 1)
        edit = ContentEdit.all_objects.get(organization=self.organization)
        self.assertEqual(edit.edited_body, "Operator tweak")
        self.assertEqual(edit.original_body, "A body")
        self.assertEqual(edit.sequence_id, uuid.UUID(sequence_id))

    def test_a_colleagues_comparison_is_a_404_for_this_actor(self):
        session, _comparison = self.ready_session()
        colleague = make_member(organization=self.organization, role="admin")
        colleague_comparison = bulk_create_comparisons(
            session=session,
            rows=[
                {
                    "assigned_to": colleague,
                    "candidate_a": {"body": "A"},
                    "candidate_b": {"body": "B"},
                }
            ],
        )[0]
        colleague_comparison.prescreen_status = TrainerComparison.PrescreenStatus.PASSED
        colleague_comparison.save(update_fields=["prescreen_status", "updated_at"])

        response = self.api().post(
            self._pick_url(session, colleague_comparison), {"choice": "a"}
        )

        self.assertEqual(response.status_code, 404)


class ApplyRecenterReviewTests(_TrainerFixture):
    def test_apply_refuses_an_incomplete_session_with_a_409_and_a_reason(self):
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

        response = self.api().post(
            reverse("trainer:session-apply", kwargs={"session_id": session.id})
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"applied": False, "reason": "comparisons_pending"})

    def test_recenter_creates_a_follow_up_and_refuses_an_unapplied_source(self):
        session, comparison = self.ready_session()
        self.api().post(
            reverse(
                "trainer:comparison-pick",
                kwargs={"session_id": session.id, "comparison_id": comparison.id},
            ),
            {"choice": "a"},
        )

        created = self.api().post(
            reverse("trainer:session-recenter", kwargs={"session_id": session.id})
        )
        self.assertEqual(created.status_code, 201)
        payload = created.json()
        self.assertEqual(payload["source_session_id"], str(session.id))
        self.assertEqual(payload["purpose"], TrainerSession.Purpose.RECENTERING)
        follow_up = TrainerSession.all_objects.get(organization=self.organization, id=payload["recenter_session_id"])
        self.assertEqual(
            follow_up.metadata["recentered_from_session_id"], str(session.id)
        )
        baseline = next(
            variant
            for variant in follow_up.weighting_variants
            if variant["variant_key"] == "baseline"
        )
        self.assertEqual(
            baseline["data_source_weights"],
            {"company_research": 80, "prospect_research": 20},
        )

        refused = self.api().post(
            reverse("trainer:session-recenter", kwargs={"session_id": follow_up.id})
        )
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(refused.json()["reason"], "source_session_not_applied")

    def test_review_records_the_decision(self):
        session, comparison = self.ready_session()
        self.api().post(
            reverse(
                "trainer:comparison-pick",
                kwargs={"session_id": session.id, "comparison_id": comparison.id},
            ),
            {"choice": "a"},
        )

        response = self.api().post(
            reverse("trainer:session-review", kwargs={"session_id": session.id}),
            {"decision": "accepted", "note": "ship it"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["recorded"])
        self.assertEqual(payload["review_status"], "accepted_by_admin")
        self.assertEqual(
            payload["applied_weights_review"]["review_status"], "accepted_by_admin"
        )


class CalibrationHistoryTests(_TrainerFixture):
    def test_history_reports_applied_sessions_and_audit_events(self):
        session, comparison = self.ready_session()
        self.api().post(
            reverse(
                "trainer:comparison-pick",
                kwargs={"session_id": session.id, "comparison_id": comparison.id},
            ),
            {"choice": "a"},
        )

        payload = self.api().get(reverse("trainer:calibration-history")).json()

        self.assertEqual(len(payload["applied_sessions"]), 1)
        self.assertEqual(
            payload["applied_sessions"][0]["context_profile_name"],
            "Outbound messaging profile",
        )
        self.assertEqual(payload["applied_sessions"][0]["winning_variant_key"], "company_story_heavy")
        self.assertTrue(payload["audit_events"])
        self.assertEqual(payload["audit_events"][0]["event_type"], "preferences_applied")

    def test_history_is_empty_for_another_tenant(self):
        self.ready_session()

        payload = self.api(self.other_user).get(
            reverse("trainer:calibration-history")
        ).json()

        self.assertEqual(payload, {"applied_sessions": [], "audit_events": []})


class SessionCookieAndCsrfTests(_TrainerFixture):
    """The write path over the REAL session cookie, with CSRF enforced.

    ``force_authenticate`` bypasses CSRF by construction, so it cannot prove the
    one property a same-origin SPA depends on: an unsafe method needs the token
    the server handed out at login.
    """

    def _signed_in_client(self) -> Client:
        client = Client(enforce_csrf_checks=True)
        client.get("/api/session/")
        response = client.post(
            "/api/session/login/",
            data={"username": self.user.username, "password": "test-pass"},
            content_type="application/json",
            HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value,
        )
        self.assertEqual(response.status_code, 200, response.content)
        return client

    def test_a_session_cookie_write_without_the_csrf_token_is_refused(self):
        session, comparison = self.ready_session()
        client = self._signed_in_client()
        url = reverse(
            "trainer:comparison-pick",
            kwargs={"session_id": session.id, "comparison_id": comparison.id},
        )

        refused = client.post(url, data={"choice": "a"}, content_type="application/json")
        self.assertEqual(refused.status_code, 403)

        token = client.cookies["csrftoken"].value
        accepted = client.post(
            url,
            data={"choice": "a"},
            content_type="application/json",
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(accepted.status_code, 200, accepted.content)
        comparison.refresh_from_db()
        self.assertEqual(comparison.choice, "a")

    def test_the_session_cookie_read_path_works_and_is_tenant_scoped(self):
        self.ready_session()
        client = self._signed_in_client()

        response = client.get(reverse("trainer:recenter-runs"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"runs": [], "count": 0})
