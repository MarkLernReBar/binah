"""The seam with Organization Knowledge: what it promises, and that it fails closed.

WHAT IS PROVEN HERE. Nothing was registered from this app: startup registers the
registry contributions and no store operation. An unwired port refuses with a plain
reason and HTTP 503 instead of recording a submission nowhere or answering an
empty read that looks like "no knowledge yet".

WHAT IS NOT PROVEN HERE, STATED SO NOBODY READS THIS FILE AS MORE. That the real
Organization Knowledge store implements these three ports correctly is that
package's own suite: it owns ``services.publish``, ``lifecycle.resolve_accepted``,
``playbook.Brief`` and the accepted-relationship reads. This file pins the CONTRACT
the owner must satisfy -- the exact keys an envelope carries and the keys a result
must return -- because a mismatch there is the one failure that would silently
drop or widen knowledge.
"""

from __future__ import annotations

import uuid

from django.test import TestCase

from organization_knowledge.registries import knowledge_registry

from knowledge_inputs import ports
from knowledge_inputs.bindings import OUTPUT_KINDS
from knowledge_inputs.tests.support import (
    BoundOrganizationTestCase,
    RecordingIntake,
    RecordingReader,
    organization_test_scope,
)


class UnwiredPortTests(TestCase):
    def setUp(self):
        ports.clear_ports_for_tests()
        self.addCleanup(ports.clear_ports_for_tests)

    def test_intake_delivery_refuses_by_name_when_nothing_is_wired(self):
        with self.assertRaises(ports.KnowledgeInputsUnavailable) as caught:
            ports.deliver_intake({"provider_key": "interaction_record_evidence"})

        message = str(caught.exception)
        self.assertIn("not wired on this server yet", message)
        self.assertIn("recorded nowhere", message)

    def test_each_output_kind_refuses_by_name_when_its_reader_is_missing(self):
        for kind in OUTPUT_KINDS:
            with self.subTest(kind=kind):
                with self.assertRaises(ports.KnowledgeInputsUnavailable) as caught:
                    ports.read_output(kind, {})
                self.assertIn(kind, str(caught.exception))

    def test_an_unknown_output_kind_cannot_be_registered_at_all(self):
        with self.assertRaises(ValueError):
            ports.register_output_reader("raw_evidence", RecordingReader())

    def test_an_outcome_observer_must_name_a_registered_contract(self):
        with self.assertRaises(ports.KnowledgeInputsUnavailable):
            ports.observe_outcome("invented_observer", {})

    def test_a_registered_contract_without_a_handler_refuses(self):
        # ``research_run_outcome`` is registered by the contributions; only the
        # handler is missing, and that is what the refusal must say.
        self.assertIn("research_run_outcome", knowledge_registry.observers)
        with self.assertRaises(ports.KnowledgeInputsUnavailable) as caught:
            ports.observe_outcome("research_run_outcome", {})
        self.assertIn("not wired", str(caught.exception))

    def test_an_observer_that_is_wired_is_called_with_the_envelope(self):
        seen: list[dict] = []
        ports.register_outcome_observer("research_run_outcome", lambda envelope: seen.append(envelope) or {"outcome_ref": "run-1"})

        result = ports.observe_outcome("research_run_outcome", {"run_id": "run-1"})

        self.assertEqual(result["outcome_ref"], "run-1")
        self.assertEqual(seen, [{"run_id": "run-1"}])

    def test_registration_is_keyed_by_name_so_startup_never_doubles_it(self):
        first = RecordingIntake()
        second = RecordingReader()
        ports.register_intake_delivery(first)
        ports.register_intake_delivery(second)  # a re-``ready()`` replaces the entry
        ports.register_output_reader("accepted_fact", second)

        self.assertTrue(ports.intake_delivery_registered())
        self.assertEqual(ports.registered_output_kinds(), ("accepted_fact",))


class SubmissionWithNoWiredStoreTests(BoundOrganizationTestCase):
    """A bound, admissible submission still refuses when the store is absent."""

    def setUp(self):
        super().setUp()
        ports.clear_ports_for_tests()

    def test_the_binding_is_declared_and_the_submission_still_refuses(self):
        self.declare()

        with self.assertRaises(ports.KnowledgeInputsUnavailable):
            self.submit()

        from knowledge_inputs.models import KnowledgeInputEvent

        self.assertEqual(
            KnowledgeInputEvent.all_objects.filter(organization=self.organization).count(), 0
        )


class EnvelopeContractTests(BoundOrganizationTestCase):
    """The exact envelope and result keys the owning surface must implement."""

    def test_the_envelope_carries_every_field_the_publish_contract_needs(self):
        self.declare()

        self.submit()

        envelope = self.intake.envelopes[0]
        # ``organization_knowledge.schemas/knowledge.publish.v1.schema.json`` requires
        # these six; the display and audit keys are this boundary's own.
        for required in (
            "provider_key",
            "object_type",
            "source_ref",
            "payload",
            "observed_at",
            "idempotency_key",
        ):
            self.assertIn(required, envelope)
        self.assertEqual(
            set(envelope),
            {
                "organization_id",
                "binding",
                "surface_key",
                "provider_key",
                "object_type",
                "claim_type",
                "source_ref",
                "payload",
                "payload_hash",
                "observed_at",
                "idempotency_key",
                "submitted_by",
                "request_id",
            },
        )
        # The organization travels server-issued, never from the client body.
        self.assertEqual(envelope["organization_id"], str(self.organization.id))
        self.assertEqual(uuid.UUID(envelope["organization_id"]), self.organization.id)

    def test_a_result_without_a_revision_identity_is_refused(self):
        self.intake.missing_revision = True
        self.declare()

        with self.assertRaises(ports.KnowledgeInputsUnavailable) as caught:
            self.submit()

        self.assertIn("no revision identity", str(caught.exception))

    def test_the_read_request_carries_the_allow_lists_the_reader_must_apply(self):
        from knowledge_inputs.service import InputRequestContext, read_outputs

        self.declare_output()
        context = InputRequestContext.from_system_principal(
            organization=self.organization,
            actor_id="system:reader",
            action="read",
            purpose="contract read",
            request_id=f"read:{uuid.uuid4()}",
        )

        with organization_test_scope(self.organization):
            read_outputs(context, binding_key="research_fact_read", kind="typed_relationship")

        request = self.reader.requests[0]
        self.assertEqual(
            set(request),
            {
                "organization_id",
                "kind",
                "binding",
                "query",
                "object_types",
                "claim_types",
                "relationship_types",
                "grounding_provider_keys",
                "brief_ref",
                "limit",
                "requested_by",
                "request_id",
            },
        )
        self.assertEqual(request["relationship_types"], ["competes_with"])
        self.assertEqual(request["grounding_provider_keys"], [])
