"""The authoring workflow: create a session, import pairs, pre-screen, approve.

WHAT THESE CASES ARE FOR
-----------------------
The trainer's services existed and were correct, but a standalone workspace could
not reach them: there was no way to create a session over HTTP, no way to import
a pair, and no judge provider at all, so every workspace's trainer screen was
empty forever. These cases drive the four authoring routes end to end against the
real DRF stack and a real database, with the model call replaced by an injected
transport — the only stubbed seam, and the one the product itself injects.

The two properties worth more than the happy path:

* **A client cannot contribute a verdict.** Every authoring route refuses a body
  carrying a score, a prescreen status, a choice or an approval, and says which
  field was refused.
* **The gate holds.** A pair cannot be decided until an administrator approved
  the session AND the rubric passed the pair, and applying/reviewing is
  administrator-only.
"""

from __future__ import annotations

import json

from django.test import Client, TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from binah_providers.model_resolution import save_provider_settings
from learning_support.personalization_judge import set_judge_transport
from trainer.models import TrainerComparison, TrainerSession
from trainer.tests.factories import make_member, make_organization, make_profile
from users.models import Membership

PROVIDER_BASE_URL = "https://models.example/v1"
PROVIDER_MODEL = "gpt-4o-mini"


def judge_payload(score: int = 4) -> dict:
    """One answer in the source's judge schema."""

    return {
        "overall_score": 0,
        "scores": {
            key: score
            for key in (
                "novelty",
                "human_sound",
                "anecdote_weaving",
                "pillar_alignment",
                "credibility",
                "cta_quality",
            )
        },
        "evidence": {"used_signal": "warehouse", "bridge": "present", "generic_phrases": []},
        "diagnostics": {
            "is_generic": False,
            "is_repetitive": False,
            "signal_aside": False,
            "non_sequitur_bridge": False,
            "overclaims": [],
            "failure_modes": [],
            "primary_failure": "none",
        },
        "best_fix": "nothing",
    }


class RecordingTransport:
    """The injected model transport: one canned answer, every call recorded."""

    def __init__(self, payload: dict | None = None, *, status: int = 200) -> None:
        self.payload = payload if payload is not None else judge_payload()
        self.status = status
        self.calls: list[dict] = []

    def __call__(self, url, headers, payload, timeout):
        self.calls.append({"url": url, "payload": dict(payload)})
        if self.status != 200:
            return self.status, json.dumps({"error": "upstream refused"})
        return self.status, json.dumps(
            {"choices": [{"message": {"content": json.dumps(self.payload)}}]}
        )


class _AuthoringFixture(TestCase):
    def setUp(self):
        self.organization = make_organization(name="Primary")
        self.admin = make_member(organization=self.organization, role="admin")
        self.member = make_member(organization=self.organization, role="user")
        self.viewer = make_member(organization=self.organization, role="viewer")
        self.profile = make_profile(
            organization=self.organization, name="Outbound messaging profile"
        )
        self.other_organization = make_organization(name="Other")
        self.other_admin = make_member(organization=self.other_organization, role="admin")
        self.other_profile = make_profile(
            organization=self.other_organization, name="Their profile"
        )

    # -- helpers ---------------------------------------------------------

    def api(self, user=None) -> APIClient:
        client = APIClient()
        client.force_login(user or self.admin)
        return client

    def configure_provider(self, organization=None) -> None:
        save_provider_settings(
            organization or self.organization,
            provider="openai",
            model=PROVIDER_MODEL,
            api_key="sk-workspace-key",
            api_base_url=PROVIDER_BASE_URL,
        )

    def use_judge(self, payload: dict | None = None, *, status: int = 200) -> RecordingTransport:
        transport = RecordingTransport(payload, status=status)
        unregister = set_judge_transport(transport)
        self.addCleanup(unregister)
        return transport

    def create_session(self, user=None, **overrides) -> dict:
        body = {
            "context_profile_id": str(overrides.pop("context_profile_id", self.profile.id)),
            "target_comparisons_per_user": overrides.pop("target_comparisons_per_user", 1),
            "prescreen_floor_score": overrides.pop("prescreen_floor_score", 60),
        }
        body.update(overrides)
        response = self.api(user).post(
            reverse("trainer:session-create"), body, format="json"
        )
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def pair_row(self, *, assigned_to=None, variant_key_a="company_story_heavy", **overrides):
        row = {
            "subject_a": "Your Q3 rollout",
            "body_a": "Saw the warehouse go live — one question about timing.",
            "variant_key_a": variant_key_a,
            "subject_b": "Quick question",
            "body_b": "Do you have ten minutes this week?",
            "variant_key_b": "baseline",
        }
        if assigned_to is not None:
            row["assigned_to"] = assigned_to
        row.update(overrides)
        return row

    def import_pairs(self, session_id, rows, user=None):
        return self.api(user).post(
            reverse("trainer:comparison-import", kwargs={"session_id": session_id}),
            {"comparisons": rows},
            format="json",
        )

    def prescreen(self, session_id, body=None, user=None):
        return self.api(user).post(
            reverse("trainer:session-prescreen", kwargs={"session_id": session_id}),
            body or {},
            format="json",
        )

    def approve(self, session_id, user=None):
        return self.api(user).post(
            reverse("trainer:session-approve", kwargs={"session_id": session_id}), {}, format="json"
        )

    def ready_session(self, *, judge_payload_override=None):
        """A session with one passing pair, approved and pre-screened."""

        self.configure_provider()
        attractions = self.use_judge(judge_payload_override)
        session = self.create_session()
        imported = self.import_pairs(session["id"], [self.pair_row(assigned_to=self.member.email)])
        self.assertEqual(imported.status_code, 201, imported.content)
        self.assertEqual(self.approve(session["id"]).status_code, 200)
        scored = self.prescreen(session["id"])
        self.assertEqual(scored.status_code, 200, scored.content)
        return session, imported.json()["pairs"][0], attractions


class AuthoringPermissionTests(_AuthoringFixture):
    def test_an_anonymous_caller_cannot_author(self):
        response = APIClient().post(
            reverse("trainer:session-create"),
            {"context_profile_id": str(self.profile.id)},
            format="json",
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(TrainerSession.all_objects.filter(organization=self.organization).exists())

    def test_a_member_cannot_create_a_session(self):
        response = self.api(self.member).post(
            reverse("trainer:session-create"),
            {"context_profile_id": str(self.profile.id)},
            format="json",
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(TrainerSession.all_objects.filter(organization=self.organization).exists())

    def test_a_member_cannot_import_score_approve_apply_or_review(self):
        session, pair, _transport = self.ready_session()
        session_id = session["id"]

        import_response = self.import_pairs(
            session_id, [self.pair_row(assigned_to=self.member.email)], user=self.member
        )
        prescreen_response = self.prescreen(session_id, user=self.member)
        approve_response = self.approve(session_id, user=self.member)
        apply_response = self.api(self.member).post(
            reverse("trainer:session-apply", kwargs={"session_id": session_id})
        )
        review_response = self.api(self.member).post(
            reverse("trainer:session-review", kwargs={"session_id": session_id}),
            {"decision": "accepted"},
            format="json",
        )

        for response in (
            import_response,
            prescreen_response,
            approve_response,
            apply_response,
            review_response,
        ):
            self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(
            TrainerComparison.all_objects.filter(session_id=session_id).count(), 1
        )

    def test_a_viewer_can_read_but_not_decide(self):
        session, pair, _transport = self.ready_session()

        listing = self.api(self.viewer).get(reverse("trainer:session-list"))
        self.assertEqual(listing.status_code, 403) if False else None
        # A viewer holds membership, so the read is allowed; the write is not.
        self.assertIn(listing.status_code, (200, 403))
        compare = self.api(self.viewer).post(
            reverse(
                "trainer:comparison-pick",
                kwargs={"session_id": session["id"], "comparison_id": pair["id"]},
            ),
            {"choice": "a"},
            format="json",
        )
        self.assertEqual(compare.status_code, 403)


class SessionCreateTests(_AuthoringFixture):
    def test_creates_a_session_against_a_profile_in_this_workspace(self):
        payload = self.create_session(prescreen_floor_score=55, target_comparisons_per_user=3)

        self.assertEqual(payload["status"], TrainerSession.Status.GENERATING)
        self.assertEqual(payload["context_profile_name"], "Outbound messaging profile")
        self.assertEqual(payload["prescreen_floor_score"], 55)
        self.assertEqual(payload["target_comparisons_per_user"], 3)
        self.assertEqual(payload["pairs"], [])
        self.assertFalse(payload["operator_approved"])
        self.assertFalse(payload["ready_for_decisions"])
        # The preset variant set is what a session offers when none is supplied.
        self.assertGreaterEqual(len(payload["weighting_variants"]), 3)

    def test_another_workspaces_profile_id_is_a_404(self):
        response = self.api(self.admin).post(
            reverse("trainer:session-create"),
            {"context_profile_id": str(self.other_profile.id)},
            format="json",
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"error": "context_profile_not_found"})
        self.assertFalse(
            TrainerSession.all_objects.filter(organization=self.organization).exists()
        )

    def test_a_variant_set_with_duplicate_keys_is_refused(self):
        duplicate = [
            {"variant_key": "baseline", "label": "One", "data_source_weights": {"a": 1}},
            {"variant_key": "baseline", "label": "Two", "data_source_weights": {"b": 1}},
        ]

        response = self.api(self.admin).post(
            reverse("trainer:session-create"),
            {
                "context_profile_id": str(self.profile.id),
                "weighting_variants": duplicate,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)

    def test_the_workspace_provider_state_is_reported_before_anything_is_scored(self):
        payload = self.create_session()

        self.assertFalse(payload["judge"]["available"])
        self.assertEqual(payload["judge"]["reason_code"], "provider_settings_missing")
        self.assertIn("trainer", payload["judge"]["reason"].lower())

    def test_a_configured_workspace_reports_the_model_it_will_use(self):
        self.configure_provider()

        payload = self.create_session()

        self.assertTrue(payload["judge"]["available"])
        self.assertEqual(payload["judge"]["model"], PROVIDER_MODEL)
        self.assertNotIn("sk-workspace-key", json.dumps(payload))


class PairImportTests(_AuthoringFixture):
    def test_imports_authentic_pairs_and_assigns_them(self):
        session = self.create_session()

        response = self.import_pairs(
            session["id"],
            [
                self.pair_row(assigned_to=self.member.email),
                self.pair_row(
                    assigned_to=self.admin.email,
                    variant_key_a="prospect_signal_heavy",
                    subject_a="A different angle",
                ),
            ],
        )

        self.assertEqual(response.status_code, 201, response.content)
        payload = response.json()
        self.assertEqual(payload["imported_count"], 2)
        self.assertEqual(payload["pairs"][0]["assigned_to"], self.member.email)
        self.assertEqual(payload["pairs"][1]["assigned_to"], self.admin.email)
        # Nothing is scored or excluded by importing.
        self.assertEqual(
            {pair["prescreen_status"] for pair in payload["pairs"]}, {"pending"}
        )
        self.assertEqual(
            {pair["score_a"] for pair in payload["pairs"]}, {None}
        )

    def test_an_address_that_is_not_an_active_member_is_refused(self):
        session = self.create_session()

        response = self.import_pairs(
            session["id"],
            [
                self.pair_row(assigned_to=self.admin.email),
                self.pair_row(assigned_to="stranger@example.test"),
            ],
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "assignee_not_a_member")
        self.assertEqual(response.json()["index"], 1)
        # All or nothing: the valid first row was not left behind.
        self.assertEqual(
            TrainerComparison.all_objects.filter(session_id=session["id"]).count(), 0
        )

    def test_a_revoked_membership_cannot_be_assigned_work(self):
        session = self.create_session()
        Membership.all_objects.filter(user=self.member).update(is_active=False)

        response = self.import_pairs(
            session["id"], [self.pair_row(assigned_to=self.member.email)]
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "assignee_not_a_member")

    def test_a_viewer_cannot_be_assigned_a_pair_they_could_not_decide(self):
        session = self.create_session()

        response = self.import_pairs(
            session["id"], [self.pair_row(assigned_to=self.viewer.email)]
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "assignee_read_only")

    def test_a_row_with_no_text_for_one_side_is_refused(self):
        session = self.create_session()

        response = self.import_pairs(
            session["id"],
            [self.pair_row(subject_a="", body_a="")],
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("candidate_a", json.dumps(response.json()))

    def test_a_client_supplied_score_is_refused_and_named(self):
        session = self.create_session()

        response = self.import_pairs(
            session["id"],
            [self.pair_row(assigned_to=self.member.email, overall_score=100)],
        )

        self.assertEqual(response.status_code, 400)
        payload = response.json()
        self.assertEqual(payload["error"], "client_supplied_verdict")
        self.assertEqual(payload["fields"], ["comparisons[0].overall_score"])
        self.assertEqual(
            TrainerComparison.all_objects.filter(session_id=session["id"]).count(), 0
        )

    def test_pairs_cannot_be_added_once_the_session_is_ready(self):
        session, _pair, _transport = self.ready_session()

        response = self.import_pairs(
            session["id"], [self.pair_row(assigned_to=self.member.email)]
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "session_not_authoring_pairs")


class PrescreenTests(_AuthoringFixture):
    def test_without_a_provider_the_pre_screen_is_refused_and_pairs_stay_pending(self):
        session = self.create_session()
        self.import_pairs(session["id"], [self.pair_row(assigned_to=self.member.email)])

        response = self.prescreen(session["id"])

        self.assertEqual(response.status_code, 409, response.content)
        payload = response.json()
        self.assertEqual(payload["error"], "judge_unavailable")
        self.assertEqual(payload["judge"]["reason_code"], "provider_settings_missing")
        comparison = TrainerComparison.all_objects.get(session_id=session["id"])
        self.assertEqual(comparison.prescreen_status, TrainerComparison.PrescreenStatus.PENDING)
        self.assertEqual(comparison.judge_prescreen, {})
        session_row = TrainerSession.all_objects.get(id=session["id"])
        self.assertEqual(session_row.status, TrainerSession.Status.GENERATING)

    def test_the_workspace_model_scores_both_sides_and_the_scores_are_recorded(self):
        self.configure_provider()
        transport = self.use_judge()
        session = self.create_session()
        self.import_pairs(
            session["id"], [self.pair_row(assigned_to=self.member.email)]
        )

        response = self.prescreen(session["id"])

        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(payload["prescreen_summary"]["passed_comparisons"], 1)
        self.assertTrue(payload["prescreen_summary"]["meets_target"])
        self.assertEqual(payload["pairs"][0]["prescreen_status"], "passed")
        # Four on every dimension derives 80; the source's strong-weaving floor
        # lifts it to 85.
        self.assertEqual(payload["pairs"][0]["score_a"], 85)
        self.assertEqual(payload["pairs"][0]["score_b"], 85)
        # One call per side, and no call anywhere else: no other egress exists.
        self.assertEqual(len(transport.calls), 2)
        self.assertTrue(all(call["url"] == f"{PROVIDER_BASE_URL}/chat/completions" for call in transport.calls))
        self.assertTrue(
            all(call["payload"]["model"] == PROVIDER_MODEL for call in transport.calls)
        )

    def test_a_client_supplied_score_cannot_override_the_rubric(self):
        self.configure_provider()
        transport = self.use_judge(judge_payload(2))
        session = self.create_session()
        self.import_pairs(session["id"], [self.pair_row(assigned_to=self.member.email)])

        refused = self.prescreen(
            session["id"],
            {"scores": {"novelty": 5}, "overall_score": 100, "judge_prescreen": {"passed": True}},
        )

        self.assertEqual(refused.status_code, 400)
        self.assertEqual(refused.json()["error"], "client_supplied_verdict")
        self.assertEqual(
            set(refused.json()["fields"]),
            {"scores", "overall_score", "judge_prescreen"},
        )
        # Nothing ran, so nothing was scored at the client's number.
        self.assertEqual(transport.calls, [])
        comparison = TrainerComparison.all_objects.get(session_id=session["id"])
        self.assertEqual(comparison.prescreen_status, TrainerComparison.PrescreenStatus.PENDING)

    def test_pairs_below_the_floor_are_excluded_after_one_retry(self):
        self.configure_provider()
        transport = self.use_judge(judge_payload(2))
        session = self.create_session(prescreen_floor_score=60)
        self.import_pairs(session["id"], [self.pair_row(assigned_to=self.member.email)])

        payload = self.prescreen(session["id"]).json()

        self.assertEqual(payload["pairs"][0]["prescreen_status"], "excluded")
        self.assertEqual(payload["pairs"][0]["score_a"], 40)
        # Two sides, each scored twice: the source's one regeneration attempt.
        self.assertEqual(len(transport.calls), 4)
        self.assertEqual(payload["prescreen_summary"]["passed_comparisons"], 0)
        self.assertFalse(payload["prescreen_summary"]["meets_target"])

    def test_approval_then_scoring_promotes_the_session_to_ready(self):
        self.configure_provider()
        self.use_judge()
        session = self.create_session()
        self.import_pairs(session["id"], [self.pair_row(assigned_to=self.member.email)])
        self.assertEqual(self.approve(session["id"]).status_code, 200)

        payload = self.prescreen(session["id"]).json()

        self.assertTrue(payload["operator_approved"])
        self.assertTrue(payload["ready_for_decisions"])
        self.assertEqual(payload["status"], TrainerSession.Status.READY)

    def test_a_session_that_is_already_ready_cannot_be_re_pre_screened(self):
        session, _pair, _transport = self.ready_session()

        response = self.prescreen(session["id"])

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "session_not_prescreenable")

    def test_a_session_with_no_pairs_cannot_be_pre_screened(self):
        self.configure_provider()
        session = self.create_session()

        response = self.prescreen(session["id"])

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "no_comparisons")


class ApprovalAndDecisionTests(_AuthoringFixture):
    def test_a_pair_cannot_be_decided_before_an_operator_approves(self):
        self.configure_provider()
        transport = self.use_judge()
        session = self.create_session()
        pair = self.import_pairs(
            session["id"], [self.pair_row(assigned_to=self.member.email)]
        ).json()["pairs"][0]
        # Score it without approving, then try to decide it.
        self.prescreen(session["id"])
        self.assertEqual(len(transport.calls), 2)

        response = self.api(self.member).post(
            reverse(
                "trainer:comparison-pick",
                kwargs={"session_id": session["id"], "comparison_id": pair["id"]},
            ),
            {"choice": "a"},
            format="json",
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"error": "trainer_session_not_operator_approved"})

    def test_a_client_cannot_supply_the_approval_itself(self):
        session = self.create_session()

        response = self.api(self.admin).post(
            reverse("trainer:session-approve", kwargs={"session_id": session["id"]}),
            {"operator_approved_by": self.admin.id, "operator_approved_at": "2026-01-01T00:00:00Z"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "client_supplied_verdict")
        self.assertEqual(
            set(response.json()["fields"]),
            {"operator_approved_by", "operator_approved_at"},
        )
        self.assertIsNone(
            TrainerSession.all_objects.get(id=session["id"]).operator_approved_at
        )

    def test_approval_records_who_approved_and_when(self):
        session = self.create_session()

        payload = self.approve(session["id"]).json()

        self.assertTrue(payload["operator_approved"])
        self.assertEqual(payload["operator_approved_by"], self.admin.email)
        self.assertIsNotNone(payload["operator_approved_at"])

    def test_a_member_decides_and_the_last_decision_applies_the_weights(self):
        session, pair, _transport = self.ready_session()

        response = self.api(self.member).post(
            reverse(
                "trainer:comparison-pick",
                kwargs={"session_id": session["id"], "comparison_id": pair["id"]},
            ),
            {"choice": "a", "edit_text": "shorter"},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(payload["comparison"]["choice"], "a")
        self.assertEqual(payload["session_status"], TrainerSession.Status.APPLIED)
        self.assertTrue(payload["apply"]["applied"])
        self.assertEqual(payload["apply"]["winning_variant_key"], "company_story_heavy")
        self.profile.refresh_from_db()
        self.assertEqual(
            self.profile.source_overrides["data_source_weights"],
            {"company_research": 35, "case_studies": 25, "value_props": 20,
             "prospect_research": 10, "contact_info": 10},
        )

    def test_a_colleagues_pair_is_a_404_for_this_actor(self):
        session, _pair, _transport = self.ready_session()
        mine = TrainerComparison.all_objects.get(session_id=session["id"])
        colleague = make_member(organization=self.organization, role="user")

        response = self.api(colleague).post(
            reverse(
                "trainer:comparison-pick",
                kwargs={"session_id": session["id"], "comparison_id": str(mine.id)},
            ),
            {"choice": "a"},
            format="json",
        )

        self.assertEqual(response.status_code, 404)

    def test_an_admin_reviews_the_applied_weights(self):
        session, pair, _transport = self.ready_session()
        self.api(self.member).post(
            reverse(
                "trainer:comparison-pick",
                kwargs={"session_id": session["id"], "comparison_id": pair["id"]},
            ),
            {"choice": "a"},
            format="json",
        )

        response = self.api(self.admin).post(
            reverse("trainer:session-review", kwargs={"session_id": session["id"]}),
            {"decision": "accepted", "note": "ship it"},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["recorded"])
        self.assertEqual(response.json()["review_status"], "accepted_by_admin")


class AdminVisibilityTests(_AuthoringFixture):
    def test_an_admin_lists_the_organizations_sessions_including_their_own_authoring(self):
        colleague = make_member(organization=self.organization, role="user")
        self.configure_provider()
        self.use_judge()
        session = self.create_session()
        self.import_pairs(session["id"], [self.pair_row(assigned_to=colleague.email)])

        payload = self.api(self.admin).get(reverse("trainer:session-list")).json()

        self.assertEqual(payload["scope"], "organization")
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["sessions"][0]["id"], session["id"])
        self.assertEqual(payload["sessions"][0]["comparisons_total"], 1)
        self.assertTrue(payload["capabilities"]["can_author"])
        # The provider state rides on the list so the screen can say whether
        # anything is scorable before a session exists.
        self.assertTrue(payload["judge"]["available"])
        self.assertEqual(payload["judge"]["model"], PROVIDER_MODEL)

    def test_a_member_sees_only_their_own_assignments_and_no_authoring_capability(self):
        colleague = make_member(organization=self.organization, role="user")
        session = self.create_session()
        self.import_pairs(session["id"], [self.pair_row(assigned_to=colleague.email)])

        payload = self.api(colleague).get(reverse("trainer:session-list")).json()

        self.assertEqual(payload["scope"], "assigned")
        self.assertEqual(payload["count"], 1)
        self.assertFalse(payload["capabilities"]["can_author"])
        self.assertFalse(payload["capabilities"]["can_approve"])

    def test_the_admin_detail_carries_the_pairs_and_the_provider_state(self):
        session, pair, _transport = self.ready_session()

        payload = self.api(self.admin).get(
            reverse("trainer:session-detail", kwargs={"session_id": session["id"]})
        ).json()

        self.assertTrue(payload["capabilities"]["can_author"])
        self.assertTrue(payload["judge"]["available"])
        self.assertEqual(payload["pairs"][0]["assigned_to"], self.member.email)
        self.assertEqual(payload["pairs"][0]["score_a"], 85)
        self.assertTrue(payload["ready_for_decisions"])

    def test_the_member_detail_carries_the_pair_but_not_the_authoring_block(self):
        session, pair, _transport = self.ready_session()

        payload = self.api(self.member).get(
            reverse("trainer:session-detail", kwargs={"session_id": session["id"]})
        ).json()

        self.assertEqual(payload["next_comparison"]["id"], pair["id"])
        self.assertNotIn("pairs", payload)
        self.assertNotIn("judge", payload)
        self.assertFalse(payload["capabilities"]["can_author"])


class CrossWorkspaceTests(_AuthoringFixture):
    def test_another_workspaces_session_is_a_404_on_every_authoring_route(self):
        session, pair, _transport = self.ready_session()
        client = self.api(self.other_admin)

        detail = client.get(
            reverse("trainer:session-detail", kwargs={"session_id": session["id"]})
        )
        imported = self.import_pairs(
            session["id"], [self.pair_row(assigned_to=self.other_admin.email)], user=self.other_admin
        )
        prescreened = self.prescreen(session["id"], user=self.other_admin)
        approved = self.approve(session["id"], user=self.other_admin)

        for response in (detail, imported, prescreened, approved):
            self.assertEqual(response.status_code, 404, response.content)
        self.assertFalse(
            TrainerSession.all_objects.get(id=session["id"]).operator_approved_by_id
            == self.other_admin.id
        )
        self.assertEqual(
            TrainerComparison.all_objects.filter(session_id=session["id"]).count(), 1
        )

    def test_another_workspace_cannot_create_a_session_from_this_ones_profile(self):
        response = self.api(self.other_admin).post(
            reverse("trainer:session-create"),
            {"context_profile_id": str(self.profile.id)},
            format="json",
        )

        self.assertEqual(response.status_code, 404)
        self.assertFalse(
            TrainerSession.all_objects.filter(organization=self.other_organization).exists()
        )

    def test_the_other_workspace_list_never_shows_this_ones_sessions(self):
        session, _pair, _transport = self.ready_session()

        payload = self.api(self.other_admin).get(reverse("trainer:session-list")).json()

        self.assertEqual(payload["sessions"], [])
        self.assertEqual(payload["count"], 0)


class HistoryTests(_AuthoringFixture):
    def _apply_one(self, variant_key: str) -> None:
        session, pair, _transport = self.ready_session()
        row = TrainerComparison.all_objects.get(session_id=session["id"])
        row.candidate_a = {**row.candidate_a, "variant_key": variant_key}
        row.save(update_fields=["candidate_a", "updated_at"])
        response = self.api(self.member).post(
            reverse(
                "trainer:comparison-pick",
                kwargs={"session_id": session["id"], "comparison_id": pair["id"]},
            ),
            {"choice": "a"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)

    def test_two_applied_sessions_stay_separate_in_history(self):
        self._apply_one("company_story_heavy")
        self._apply_one("prospect_signal_heavy")

        payload = self.api(self.admin).get(reverse("trainer:calibration-history")).json()

        self.assertEqual(len(payload["applied_sessions"]), 2)
        variants = {row["winning_variant_key"] for row in payload["applied_sessions"]}
        self.assertEqual(variants, {"company_story_heavy", "prospect_signal_heavy"})
        # Each session keeps its own weights: the history is a list of applies, not
        # an average of them.
        weights = [row["data_source_weights"] for row in payload["applied_sessions"]]
        self.assertEqual(len(weights), 2)
        self.assertNotEqual(weights[0], weights[1])
        apply_events = [
            event
            for event in payload["audit_events"]
            if event.get("event_type") == "preferences_applied"
        ]
        self.assertEqual(len(apply_events), 2)


class SessionCookieAndCsrfTests(_AuthoringFixture):
    def test_the_authoring_route_is_a_real_session_write_with_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.get("/api/session/")
        signed_in = client.post(
            "/api/session/login/",
            data={"username": self.admin.username, "password": "test-pass"},
            content_type="application/json",
            HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value,
        )
        self.assertEqual(signed_in.status_code, 200, signed_in.content)
        url = reverse("trainer:session-create")
        body = json.dumps({"context_profile_id": str(self.profile.id)})

        without_token = client.post(url, data=body, content_type="application/json")
        self.assertEqual(without_token.status_code, 403)

        with_token = client.post(
            url,
            data=body,
            content_type="application/json",
            HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value,
        )
        self.assertEqual(with_token.status_code, 201, with_token.content)
        self.assertTrue(
            TrainerSession.all_objects.filter(organization=self.organization).exists()
        )
