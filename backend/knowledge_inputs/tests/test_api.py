"""The HTTP contract: who may call what, and what a refusal looks like.

Two arms carry most of the weight here. The ADMIN/MEMBER split is enforced at the
route and again where the trusted context is minted, so a future view naming a
weaker permission class cannot quietly turn declaration into a member-level act.
And ORGANIZATION NEVER COMES FROM THE BODY: a payload that names one is refused,
because the organization a request acts for is a property of the session.
"""

from __future__ import annotations

import uuid

from django.test import Client, TestCase, override_settings
from django.utils import timezone

from knowledge_inputs import ports
from knowledge_inputs.tests.support import RecordingIntake, RecordingReader
from users.tests.factories import make_member

BASE = "/api/v1/knowledge-inputs"
PASSWORD = "correct-horse-battery"

INTERACTION_DECLARATION = {
    "key": "call_transcript_intake",
    "version": "v1",
    "surface_key": "brain_training",
    "provider_keys": ["interaction_record_evidence"],
    "object_types": ["conversation_transcript"],
    "claim_types": ["decision_rationale"],
}

OUTPUT_DECLARATION = {
    "key": "research_fact_read",
    "version": "v1",
    "surface_key": "brain_training",
    "output_kinds": ["accepted_fact"],
    "object_types": ["company_research"],
    "claim_types": ["research_context_fact"],
}


class ApiTestCase(TestCase):
    def setUp(self):
        ports.clear_ports_for_tests()
        self.addCleanup(ports.clear_ports_for_tests)
        self.intake = RecordingIntake()
        ports.register_intake_delivery(self.intake)
        self.reader = RecordingReader()
        ports.register_output_reader("accepted_fact", self.reader)
        self.organization, self.admin, _p, _m = make_member(role="admin")
        self.client = Client()

    def _login(self, user, organization):
        self.client.force_login(user)
        session = self.client.session
        session["organization_id"] = str(organization.id)
        session.save()

    def _post(self, path, body):
        return self.client.post(f"{BASE}{path}", body, content_type="application/json")

    def _get(self, path):
        return self.client.get(f"{BASE}{path}")


class DeclarationRouteTests(ApiTestCase):
    def test_an_administrator_declares_an_input_binding(self):
        self._login(self.admin, self.organization)

        response = self._post("/bindings/input/", {**INTERACTION_DECLARATION, "reason": "pilot"})

        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["binding_key"], "call_transcript_intake")
        self.assertEqual(body["status"], "active")
        self.assertEqual(body["revision"], 1)

    def test_a_member_may_not_declare(self):
        _org, member, _p, _m = make_member(organization=self.organization, role="user")
        self._login(member, self.organization)

        response = self._post("/bindings/input/", INTERACTION_DECLARATION)

        self.assertEqual(response.status_code, 403, response.content)

    def test_a_viewer_may_not_declare(self):
        _org, viewer, _p, _m = make_member(organization=self.organization, role="viewer")
        self._login(viewer, self.organization)

        response = self._post("/bindings/input/", INTERACTION_DECLARATION)

        self.assertEqual(response.status_code, 403, response.content)

    def test_an_anonymous_caller_is_refused(self):
        response = self._post("/bindings/input/", INTERACTION_DECLARATION)

        self.assertIn(response.status_code, (401, 403))
        self.assertEqual(self.intake.envelope_count, 0)

    def test_an_inadmissible_declaration_is_a_typed_400(self):
        self._login(self.admin, self.organization)

        response = self._post(
            "/bindings/input/", {**INTERACTION_DECLARATION, "provider_keys": ["imaginary_evidence"]}
        )

        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "invalid_declaration")
        self.assertIn("imaginary_evidence", error["message"])

    def test_a_body_that_names_an_organization_is_refused(self):
        self._login(self.admin, self.organization)

        response = self._post(
            "/bindings/input/",
            {**INTERACTION_DECLARATION, "organization_id": str(uuid.uuid4())},
        )

        self.assertEqual(response.status_code, 400, response.content)

    def test_a_wrong_shape_is_refused_before_any_registry_work(self):
        self._login(self.admin, self.organization)

        response = self._post("/bindings/input/", {"key": "x"})

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "invalid_request")

    def test_declaring_and_revoking_an_output_binding(self):
        self._login(self.admin, self.organization)

        declared = self._post("/bindings/output/", OUTPUT_DECLARATION)
        revoked = self._post(
            "/bindings/output/revoke/",
            {"binding_key": "research_fact_read", "reason": "surface retired"},
        )

        self.assertEqual(declared.status_code, 200, declared.content)
        self.assertEqual(revoked.status_code, 200, revoked.content)
        self.assertEqual(revoked.json()["status"], "revoked")
        self.assertEqual(revoked.json()["revision"], 2)

    def test_revoking_an_undeclared_binding_is_a_typed_404(self):
        self._login(self.admin, self.organization)

        response = self._post(
            "/bindings/input/revoke/", {"binding_key": "never_declared", "reason": "n/a"}
        )

        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.json()["error"]["code"], "binding_not_declared")

    def test_the_binding_list_answers_the_current_decision(self):
        self._login(self.admin, self.organization)
        self._post("/bindings/input/", INTERACTION_DECLARATION)
        self._post("/bindings/output/", OUTPUT_DECLARATION)

        response = self._get("/bindings/")

        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual([row["binding_key"] for row in body["input_bindings"]], ["call_transcript_intake"])
        self.assertEqual([row["binding_key"] for row in body["output_bindings"]], ["research_fact_read"])


class SubmissionRouteTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self._login(self.admin, self.organization)
        self._post("/bindings/input/", INTERACTION_DECLARATION)

    def test_a_member_submits_and_gets_the_canonical_refs(self):
        _org, member, _p, _m = make_member(organization=self.organization, role="user")
        self._login(member, self.organization)

        response = self._post(
            "/events/",
            {
                "binding_key": "call_transcript_intake",
                "provider_key": "interaction_record_evidence",
                "object_type": "conversation_transcript",
                "claim_type": "decision_rationale",
                "source_ref": "transcript:7",
                "payload": {"text": "Budget lands in Q3."},
                "observed_at": timezone.now().isoformat(),
                "idempotency_key": "api-1",
            },
        )

        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["canonical_refs"]["revision_id"], str(self.intake.revision_id))
        self.assertEqual(body["binding"]["binding_key"], "call_transcript_intake")
        self.assertFalse(body["activates_knowledge"])

    def test_a_viewer_may_not_submit(self):
        _org, viewer, _p, _m = make_member(organization=self.organization, role="viewer")
        self._login(viewer, self.organization)

        response = self._post(
            "/events/",
            {
                "binding_key": "call_transcript_intake",
                "provider_key": "interaction_record_evidence",
                "object_type": "conversation_transcript",
                "source_ref": "transcript:7",
                "payload": {"text": "x"},
                "observed_at": timezone.now().isoformat(),
                "idempotency_key": "api-2",
            },
        )

        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(self.intake.envelope_count, 0)

    def test_a_submission_outside_the_binding_is_a_typed_422(self):
        response = self._post(
            "/events/",
            {
                "binding_key": "call_transcript_intake",
                "provider_key": "crm_record_evidence",
                "object_type": "conversation_transcript",
                "source_ref": "transcript:7",
                "payload": {"text": "x"},
                "observed_at": timezone.now().isoformat(),
                "idempotency_key": "api-3",
            },
        )

        self.assertEqual(response.status_code, 422, response.content)
        self.assertEqual(response.json()["error"]["code"], "outside_binding")
        self.assertEqual(self.intake.envelope_count, 0)

    def test_a_revoked_binding_answers_409(self):
        self._post(
            "/bindings/input/revoke/",
            {"binding_key": "call_transcript_intake", "reason": "retired"},
        )

        response = self._post(
            "/events/",
            {
                "binding_key": "call_transcript_intake",
                "provider_key": "interaction_record_evidence",
                "object_type": "conversation_transcript",
                "source_ref": "transcript:7",
                "payload": {"text": "x"},
                "observed_at": timezone.now().isoformat(),
                "idempotency_key": "api-4",
            },
        )

        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["error"]["code"], "binding_revoked")

    def test_a_reused_idempotency_key_answers_409(self):
        body = {
            "binding_key": "call_transcript_intake",
            "provider_key": "interaction_record_evidence",
            "object_type": "conversation_transcript",
            "source_ref": "transcript:7",
            "payload": {"text": "first"},
            "observed_at": timezone.now().isoformat(),
            "idempotency_key": "api-5",
        }
        self._post("/events/", body)

        response = self._post("/events/", {**body, "payload": {"text": "second"}})

        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["error"]["code"], "idempotency_conflict")


class OutputRouteTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self._login(self.admin, self.organization)
        self._post("/bindings/output/", OUTPUT_DECLARATION)

    def test_a_member_reads_accepted_facts_inside_the_binding(self):
        _org, member, _p, _m = make_member(organization=self.organization, role="user")
        self._login(member, self.organization)
        self.reader.rows = [
            {"claim_type": "research_context_fact", "object_type": "company_research", "text": "x"}
        ]

        response = self._get("/outputs/accepted_fact/?binding_key=research_fact_read")

        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["row_count"], 1)
        self.assertEqual(body["binding"]["binding_key"], "research_fact_read")

    def test_comma_separated_narrowing_reaches_the_reader_as_a_list(self):
        self.reader.rows = []
        response = self._get(
            "/outputs/accepted_fact/?binding_key=research_fact_read&object_types=company_research"
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.reader.requests[0]["object_types"], ["company_research"])

    def test_a_narrowing_outside_the_binding_is_a_typed_422(self):
        response = self._get(
            "/outputs/accepted_fact/?binding_key=research_fact_read&object_types=invoice"
        )

        self.assertEqual(response.status_code, 422, response.content)
        self.assertEqual(response.json()["error"]["code"], "outside_binding")
        self.assertEqual(self.reader.requests, [])

    def test_an_unknown_output_kind_is_a_typed_422(self):
        response = self._get("/outputs/raw_evidence/?binding_key=research_fact_read")

        self.assertEqual(response.status_code, 422, response.content)
        self.assertIn("raw_evidence", response.json()["error"]["message"])

    def test_a_kind_the_binding_does_not_grant_is_a_typed_422(self):
        response = self._get("/outputs/grounded_brief/?binding_key=research_fact_read")

        self.assertEqual(response.status_code, 422, response.content)
        self.assertIn("grounded_brief", response.json()["error"]["message"])


@override_settings(ROOT_URLCONF="knowledge_inputs.tests.urls")
class PortStateRouteTests(ApiTestCase):
    """The visible state of the seam, so an operator sees an unwired server."""

    def test_the_ports_contract_reports_what_is_wired(self):
        self._login(self.admin, self.organization)

        response = self.client.get(f"{BASE}/__ports/")

        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["intake_delivery_registered"])
        self.assertEqual(body["output_kinds"], ["accepted_fact"])
