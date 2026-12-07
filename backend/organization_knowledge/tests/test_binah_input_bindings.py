"""End-to-end proof that the knowledge-input boundary reaches this store.

WHAT IS REAL HERE. Everything except two arrangements:

* the governed boundary runs for real -- ``declare_input_binding``,
  ``declare_output_binding``, ``submit_input`` and ``read_outputs`` from
  ``knowledge_inputs.service``, with a real member-minted trusted context;
* the ports are the ones this app registered at ``ready()``, asserted rather than
  re-registered, so a deployment that lost the hook fails this suite;
* the intake adapter publishes a real ``KnowledgeRevision`` with its
  ``KnowledgeEvidence`` and compiles a real ``KnowledgeCandidate``;
* acceptance is a real ``publish_accepted`` by the registered publisher and
  authority, which is the only activation path there is;
* the reads are the store's own: ``browse_accepted_page`` for accepted facts,
  the catalog's live-brief rule plus ``wiki._binding_citation`` for grounded
  briefs, and ``_visible_relationship_queryset`` for typed edges.

THE TWO ARRANGEMENTS. A ``KnowledgeAccessPolicy`` is minted by
``publish_access_policy`` (a governed service) so a restricted claim really is
restricted, and one ``AcceptedKnowledgeRelationship`` row is written directly --
the same ``get_or_create`` the platform gateway performs when it accepts a
relationship item, because this build has no intake route that produces edges.
Nothing is arranged by faking a read path.

Run with, from ``backend/``:

    DJANGO_SETTINGS_MODULE=binah.settings \\
    POSTGRES_HOST=127.0.0.1 POSTGRES_PORT=… POSTGRES_DB=… \\
    BINAH_DB_USER=… BINAH_DB_PASSWORD=… DJANGO_SECRET_KEY=… \\
        pytest organization_knowledge/tests/test_binah_input_bindings.py
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Iterator

from django.test import TestCase

from knowledge_inputs import ports
from knowledge_inputs.service import (
    InputRequestContext,
    declare_input_binding,
    declare_output_binding,
    read_outputs,
    submit_input,
)
from organization_knowledge import input_bindings
from organization_knowledge.identity_access import publish_access_policy
from organization_knowledge.lifecycle import publish_accepted
from organization_knowledge.models import (
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRelationship,
    AcceptedKnowledgeRevision,
    Brief,
    KnowledgeAccessReceipt,
    KnowledgeCandidate,
    KnowledgeEvidence,
    KnowledgeOutcomeObservation,
    KnowledgeRevision,
)
from organization_knowledge.playbook import create_brief_revision, create_playbook_revision
from organization_knowledge.registries import knowledge_registry
from organization_knowledge.services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeRequestContext,
)
from tenancy.context import organization_scope
from users.access_roles import organization_bound
from users.tests.factories import make_member, make_user

INPUT_DECLARATION: dict[str, Any] = {
    "key": "research_fact_intake",
    "version": "v1",
    "surface_key": "brain_training",
    "provider_keys": ["research_record_evidence"],
    "object_types": ["company_research"],
    "claim_types": ["research_context_fact"],
}

OUTPUT_DECLARATION: dict[str, Any] = {
    "key": "research_fact_read",
    "version": "v1",
    "surface_key": "brain_training",
    "output_kinds": ["accepted_fact", "grounded_brief", "typed_relationship"],
    "object_types": ["company_research"],
    "claim_types": ["research_context_fact"],
    "relationship_types": ["competes_with"],
    "grounding_provider_keys": ["research_record_evidence"],
}

#: A payload in the registered ``research_fact`` interpretation family. The
#: family's own validator is what refuses a malformed one, so the test submits a
#: shape the registry genuinely admits.
FACT_PAYLOAD: dict[str, Any] = {
    "schema_version": "research_accepted_fact.v1",
    "subject_ref": "acme",
    "field_key": "renewal_window",
    "value": "Q4",
    "value_type": "string",
}


class InputBindingIntegrationTest(TestCase):
    """One organization, one administrator, the real ports, no recording fakes."""

    def setUp(self):
        self.organization, self.admin_user, _profile, _membership = make_member(role="admin")

    # -- scope -------------------------------------------------------------

    @contextmanager
    def scope(self) -> Iterator[None]:
        """Ambient organization plus the database bind, restored on exit."""

        with organization_scope(organization=self.organization):
            with organization_bound(self.organization.id):
                yield

    # -- trusted contexts --------------------------------------------------

    def boundary_context(self, action: str) -> InputRequestContext:
        """The context a real authenticated member's request mints."""

        return InputRequestContext.from_authenticated_member(
            request=SimpleNamespace(organization=self.organization, user=self.admin_user),
            action=action,
            purpose=f"test:{action}",
            request_id=f"test-{action}-{uuid.uuid4()}",
        )

    def system_context(self, *, write: bool = True) -> KnowledgeRequestContext:
        return KnowledgeRequestContext.from_system_principal(
            organization=self.organization,
            actor_id="system:binah-input-bindings-test",
            permission_scope=(WRITE_PERMISSION, READ_PERMISSION) if write else (READ_PERMISSION,),
            purpose="arrange store state for the input-binding suite",
            request_id=f"arrange:{uuid.uuid4()}",
            system_actor_reason="this test arranges accepted state through governed services",
        )

    # -- arrangements ------------------------------------------------------

    def declare(self) -> None:
        with self.scope():
            declare_input_binding(self.boundary_context("declare"), dict(INPUT_DECLARATION))
            declare_output_binding(self.boundary_context("declare"), dict(OUTPUT_DECLARATION))

    def submit(self, *, payload: dict[str, Any] | None = None, **overrides) -> dict[str, Any]:
        body: dict[str, Any] = {
            "binding_key": "research_fact_intake",
            "provider_key": "research_record_evidence",
            "object_type": "company_research",
            "claim_type": "research_context_fact",
            "source_ref": f"research-record:{uuid.uuid4()}",
            "payload": dict(payload or FACT_PAYLOAD),
            "observed_at": "2026-12-04T14:00:00Z",
            "idempotency_key": f"submit-{uuid.uuid4()}",
        }
        body.update(overrides)
        with self.scope():
            return submit_input(self.boundary_context("submit"), **body)

    def accept(
        self,
        candidate_id: str,
        *,
        object_type: str = "company_research",
        access_policy_ref: str = "",
    ) -> dict[str, Any]:
        with self.scope():
            return publish_accepted(
                self.system_context(),
                registry=knowledge_registry,
                configuration=input_bindings._registry_configuration(self.organization.id),
                candidate_id=candidate_id,
                publisher_key="research_accepted_publisher",
                authority_key="research_context_policy",
                object_type=object_type,
                idempotency_key=f"accept-{uuid.uuid4()}",
                access_policy_ref=access_policy_ref,
            )

    def submit_and_accept(self, *, payload=None, object_type="company_research", **overrides):
        submission = self.submit(payload=payload, **overrides)
        accepted = self.accept(
            submission["canonical_refs"]["candidate_id"], object_type=object_type
        )
        return submission, accepted

    def read(self, kind: str, **overrides) -> dict[str, Any]:
        body: dict[str, Any] = {"binding_key": "research_fact_read", "kind": kind}
        body.update(overrides)
        with self.scope():
            return read_outputs(self.boundary_context("read"), **body)

    def relation(self, source_projection_id, target_projection_id, evidence_revision_id):
        return AcceptedKnowledgeRelationship.objects.create(
            organization_id=self.organization.id,
            source_projection_id=source_projection_id,
            target_projection_id=target_projection_id,
            relationship_type="competes_with",
            evidence_revision_id=evidence_revision_id,
        )

    # -- 1. the wiring -----------------------------------------------------

    def test_connector_http_read_returns_the_receipt_for_its_rows(self):
        self.declare()
        submitted, accepted = self.submit_and_accept()
        self.assertTrue(submitted["canonical_refs"]["publish_receipt_id"])
        self.assertTrue(submitted["canonical_refs"]["candidate_receipt_id"])
        self.client.force_login(self.admin_user)
        response = self.client.get("/api/v1/knowledge-inputs/outputs/accepted_fact/",
                                   {"binding_key": OUTPUT_DECLARATION["key"]})
        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()
        self.assertEqual(result["rows"][0]["claim_id"], accepted["accepted_revision_id"])
        self.assertTrue(result["scan_complete"])
        with self.scope():
            receipt = KnowledgeAccessReceipt.all_objects.get(
                organization=self.organization, pk=result["receipt"]["receipt_id"]
            )
            self.assertEqual(receipt.result_payload["rows"], result["rows"])

    def test_the_store_registers_every_port_at_app_start(self):
        self.assertTrue(ports.intake_delivery_registered())
        self.assertEqual(
            ports.registered_output_kinds(),
            ("accepted_fact", "grounded_brief", "typed_relationship"),
        )
        # Both outcome observer contracts this build declares are wired, and the
        # registration is idempotent: a repeated ready() replaces, never doubles.
        for observer_key in ("integration_sync_outcome", "research_run_outcome"):
            self.assertIn(observer_key, knowledge_registry.observers)
        input_bindings.register_knowledge_input_ports()
        self.assertEqual(
            ports.registered_output_kinds(),
            ("accepted_fact", "grounded_brief", "typed_relationship"),
        )

    # -- 2. intake ---------------------------------------------------------

    def test_a_submission_stores_evidence_and_compiles_the_declared_candidate(self):
        self.declare()
        source_ref = f"research-record:{uuid.uuid4()}"
        submission = self.submit(source_ref=source_ref)
        refs = submission["canonical_refs"]
        self.assertFalse(submission["activates_knowledge"])
        self.assertTrue(refs["revision_id"])
        self.assertTrue(refs["candidate_id"])

        revision = KnowledgeRevision.all_objects.get(
            organization_id=self.organization.id, id=refs["revision_id"]
        )
        self.assertEqual(revision.knowledge_object_id, uuid.UUID(refs["knowledge_object_id"]))
        self.assertEqual(revision.payload, FACT_PAYLOAD)
        self.assertEqual(
            revision.knowledge_object.provider_key, "research_record_evidence"
        )
        self.assertEqual(revision.knowledge_object.object_type, "company_research")
        self.assertEqual(revision.knowledge_object.source_ref, source_ref)
        self.assertEqual(
            KnowledgeEvidence.all_objects.filter(
                organization_id=self.organization.id, revision_id=revision.id
            ).count(),
            1,
        )

        candidate = KnowledgeCandidate.all_objects.get(
            organization_id=self.organization.id, id=refs["candidate_id"]
        )
        self.assertEqual(candidate.source_revision_id, revision.id)
        self.assertEqual(candidate.claim_type, "research_context_fact")
        self.assertEqual(candidate.subject_ref, "acme")
        self.assertEqual(candidate.payload, FACT_PAYLOAD)
        self.assertEqual(candidate.candidate_hash, refs["candidate_hash"])
        self.assertEqual(candidate.evidence_hash, refs["evidence_hash"])
        self.assertEqual(candidate.compiler_key, input_bindings.INTAKE_COMPILER_KEY)
        self.assertEqual(candidate.epistemic_class, "observed")
        # Intake never activates: no accepted projection exists yet.
        self.assertFalse(
            AcceptedKnowledgeProjection.all_objects.filter(
                organization_id=self.organization.id, subject_ref="acme"
            ).exists()
        )

    def test_a_retry_with_the_same_key_delivers_once(self):
        self.declare()
        idempotency_key = f"retry-{uuid.uuid4()}"
        source_ref = f"research-record:{uuid.uuid4()}"
        first = self.submit(idempotency_key=idempotency_key, source_ref=source_ref)
        second = self.submit(idempotency_key=idempotency_key, source_ref=source_ref)
        self.assertEqual(first["submission_id"], second["submission_id"])
        self.assertEqual(
            KnowledgeRevision.all_objects.filter(
                organization_id=self.organization.id,
                knowledge_object__source_ref=first["source_ref"],
            ).count(),
            1,
        )
        self.assertEqual(
            KnowledgeCandidate.all_objects.filter(
                organization_id=self.organization.id,
                source_revision_id=first["canonical_refs"]["revision_id"],
            ).count(),
            1,
        )

    def test_a_submission_without_a_subject_is_refused_and_writes_nothing(self):
        self.declare()
        payload = {
            "schema_version": "research_accepted_fact.v1",
            "field_key": "renewal_window",
            "value": "Q4",
        }
        with self.assertRaises(input_bindings.KnowledgeInputBindingRefused) as caught:
            self.submit(payload=payload)
        self.assertIn("subject", str(caught.exception))
        self.assertFalse(
            KnowledgeRevision.all_objects.filter(
                organization_id=self.organization.id
            ).exists()
        )
        from knowledge_inputs.models import KnowledgeInputEvent

        self.assertFalse(
            KnowledgeInputEvent.all_objects.filter(
                organization_id=self.organization.id
            ).exists()
        )

    def test_an_unregistered_provider_is_refused_by_the_store(self):
        envelope = {
            "organization_id": str(self.organization.id),
            "binding": {"key": "research_fact_intake", "version": "v1"},
            "surface_key": "brain_training",
            "provider_key": "not_a_registered_provider",
            "object_type": "company_research",
            "claim_type": "research_context_fact",
            "source_ref": "research-record:1",
            "payload": dict(FACT_PAYLOAD),
            "payload_hash": "",
            "observed_at": "2026-12-04T14:00:00Z",
            "idempotency_key": f"direct-{uuid.uuid4()}",
            "submitted_by": str(self.admin_user.pk),
            "request_id": "direct",
        }
        with self.scope(), self.assertRaises(
            input_bindings.KnowledgeInputBindingRefused
        ) as caught:
            input_bindings.deliver_intake(envelope)
        self.assertIn("not registered", str(caught.exception))
        self.assertFalse(
            KnowledgeRevision.all_objects.filter(
                organization_id=self.organization.id
            ).exists()
        )

    def test_a_provider_that_does_not_publish_the_object_type_is_refused(self):
        envelope = {
            "organization_id": str(self.organization.id),
            "binding": {"key": "research_fact_intake", "version": "v1"},
            "surface_key": "brain_training",
            "provider_key": "research_record_evidence",
            "object_type": "conversation_transcript",
            "claim_type": "",
            "source_ref": "research-record:2",
            "payload": {"text": "Budget lands in Q3."},
            "payload_hash": "",
            "observed_at": "2026-12-04T14:00:00Z",
            "idempotency_key": f"direct-{uuid.uuid4()}",
            "submitted_by": str(self.admin_user.pk),
            "request_id": "direct",
        }
        with self.scope(), self.assertRaises(
            input_bindings.KnowledgeInputBindingRefused
        ) as caught:
            input_bindings.deliver_intake(envelope)
        self.assertIn("does not publish object type", str(caught.exception))

    def test_an_actor_with_no_membership_role_is_refused(self):
        outsider = make_user()
        envelope = {
            "organization_id": str(self.organization.id),
            "binding": {"key": "research_fact_intake", "version": "v1"},
            "surface_key": "brain_training",
            "provider_key": "research_record_evidence",
            "object_type": "company_research",
            "claim_type": "",
            "source_ref": "research-record:3",
            "payload": dict(FACT_PAYLOAD),
            "payload_hash": "",
            "observed_at": "2026-12-04T14:00:00Z",
            "idempotency_key": f"direct-{uuid.uuid4()}",
            "submitted_by": str(outsider.pk),
            "request_id": "direct",
        }
        with self.scope(), self.assertRaises(
            input_bindings.KnowledgeInputBindingRefused
        ) as caught:
            input_bindings.deliver_intake(envelope)
        self.assertIn("no membership role", str(caught.exception))
        self.assertFalse(
            KnowledgeRevision.all_objects.filter(
                organization_id=self.organization.id
            ).exists()
        )

    def test_a_payload_hash_that_does_not_match_the_payload_is_refused(self):
        envelope = {
            "organization_id": str(self.organization.id),
            "binding": {"key": "research_fact_intake", "version": "v1"},
            "surface_key": "brain_training",
            "provider_key": "research_record_evidence",
            "object_type": "company_research",
            "claim_type": "",
            "source_ref": "research-record:4",
            "payload": dict(FACT_PAYLOAD),
            "payload_hash": "0" * 64,
            "observed_at": "2026-12-04T14:00:00Z",
            "idempotency_key": f"direct-{uuid.uuid4()}",
            "submitted_by": str(self.admin_user.pk),
            "request_id": "direct",
        }
        with self.scope(), self.assertRaises(
            input_bindings.KnowledgeInputBindingRefused
        ) as caught:
            input_bindings.deliver_intake(envelope)
        self.assertIn("payload_hash", str(caught.exception))

    # -- 3. accepted facts -------------------------------------------------

    def test_an_accepted_fact_is_read_back_from_the_store_inside_the_binding(self):
        self.declare()
        submission, accepted = self.submit_and_accept()
        payload = self.read("accepted_fact")
        self.assertEqual(payload["row_count"], 1)
        row = payload["rows"][0]
        self.assertEqual(row["claim_id"], accepted["accepted_revision_id"])
        self.assertEqual(row["projection_id"], accepted["projection_id"])
        self.assertEqual(row["claim_type"], "research_context_fact")
        self.assertEqual(row["object_type"], "company_research")
        self.assertEqual(row["subject_ref"], "acme")
        self.assertEqual(row["authority"]["key"], "research_context_policy")
        self.assertEqual(row["payload"], FACT_PAYLOAD)
        # The evidence the claim rests on is the intake evidence row the adapter
        # wrote, named by its provider and the provider record it cites.
        self.assertEqual(len(row["evidence"]), 1)
        self.assertEqual(row["evidence"][0]["source_type"], "research_record_evidence")
        self.assertEqual(row["evidence"][0]["source_ref"], submission["source_ref"])
        self.assertTrue(
            KnowledgeEvidence.all_objects.filter(
                organization_id=self.organization.id,
                id=row["evidence"][0]["evidence_id"],
                revision_id=submission["canonical_refs"]["revision_id"],
            ).exists()
        )

    def test_a_claim_outside_the_binding_object_types_is_not_returned(self):
        self.declare()
        self.submit_and_accept()
        other = dict(FACT_PAYLOAD, subject_ref="globex")
        self.submit_and_accept(payload=other, object_type="account")
        payload = self.read("accepted_fact")
        self.assertEqual(payload["row_count"], 1)
        self.assertEqual(payload["rows"][0]["subject_ref"], "acme")

    def test_a_claim_the_member_holds_no_grant_for_is_not_returned(self):
        self.declare()
        with self.scope():
            policy = publish_access_policy(
                self.system_context(),
                policy_ref=f"restricted-{uuid.uuid4().hex[:8]}",
                required_grants=["research_internal"],
                authority_key="research_context_policy",
                authority_receipt_ref="policy-receipt",
                idempotency_key=f"policy-{uuid.uuid4()}",
            )
        submission = self.submit()
        self.accept(
            submission["canonical_refs"]["candidate_id"],
            access_policy_ref=policy["policy_ref"],
        )
        projection = AcceptedKnowledgeProjection.all_objects.get(
            organization_id=self.organization.id,
            subject_ref="acme",
        )
        self.assertEqual(projection.required_access_grants, ["research_internal"])

        # The member holds no assignment, so their resolved grants are empty and
        # the restricted claim is invisible -- not "visible because the boundary
        # asked for it".
        from organization_knowledge.access_grants import effective_access_grants

        self.assertEqual(
            effective_access_grants(
                organization=self.organization, actor=self.admin_user
            ),
            (),
        )
        payload = self.read("accepted_fact")
        self.assertEqual(payload["row_count"], 0)
        self.brief_for(str(projection.current_revision_id), slug="restricted-evidence")
        self.assertEqual(self.read("grounded_brief")["rows"], [])

    # -- 4. grounded briefs ------------------------------------------------

    def brief_for(self, source_ref: str, *, slug: str) -> Brief:
        playbook = create_playbook_revision(
            organization=self.organization,
            slug=slug,
            title=f"Renewal motion {slug}",
            motion_type="custom",
            slots=[
                {
                    "key": "pain_point",
                    "slot_type": "text",
                    "required": True,
                    "human_description": "The pain the motion leads with.",
                }
            ],
            source_bindings=[
                {
                    "slot_key": "pain_point",
                    "source_ref": source_ref,
                    "selector": "payload.value",
                }
            ],
            status="active",
        )
        return create_brief_revision(
            organization=self.organization,
            playbook=playbook,
            bindings_resolved={"pain_point": "Renewals slip in Q4."},
        )

    def test_a_grounded_brief_reports_the_providers_its_sources_resolve_to(self):
        self.declare()
        submission, accepted = self.submit_and_accept()
        brief = self.brief_for(accepted["accepted_revision_id"], slug="renewal-q4")

        payload = self.read("grounded_brief")
        self.assertEqual(payload["row_count"], 1)
        row = payload["rows"][0]
        self.assertEqual(row["brief_ref"], str(brief.brief_ref))
        self.assertEqual(row["revision"], 1)
        self.assertEqual(row["object_type"], "company_research")
        self.assertEqual(row["grounding_provider_keys"], ["research_record_evidence"])
        self.assertEqual(row["grounding_object_types"], ["company_research"])
        self.assertEqual(row["grounding_sources"][0]["provider_key"], "research_record_evidence")
        # The citation names the provider RECORD the accepted claim was drawn
        # from, which is exactly the source_ref the intake wrote.
        self.assertEqual(
            row["grounding_sources"][0]["source_ref"], submission["source_ref"]
        )
        self.assertEqual(row["bindings_resolved"], {"pain_point": "Renewals slip in Q4."})
        self.assertEqual(row["approvals_count"], 0)

    def test_a_brief_grounded_in_an_unresolvable_source_is_not_returned(self):
        self.declare()
        self.brief_for("not-a-cited-source", slug="unresolvable")
        payload = self.read("grounded_brief")
        self.assertEqual(payload["row_count"], 0)

    def test_a_brief_narrowed_by_brief_ref_returns_only_that_brief(self):
        self.declare()
        _submission, accepted = self.submit_and_accept()
        first = self.brief_for(accepted["accepted_revision_id"], slug="renewal-q4")
        self.brief_for(accepted["accepted_revision_id"], slug="renewal-q1")
        payload = self.read("grounded_brief", brief_ref=str(first.brief_ref))
        self.assertEqual(payload["row_count"], 1)
        self.assertEqual(payload["rows"][0]["brief_ref"], str(first.brief_ref))

    # -- 5. typed relationships --------------------------------------------

    def test_a_typed_relationship_reports_both_endpoints_inside_the_grant(self):
        self.declare()
        _first, acme = self.submit_and_accept()
        _second, globex = self.submit_and_accept(
            payload=dict(FACT_PAYLOAD, subject_ref="globex")
        )
        edge = self.relation(
            acme["projection_id"], globex["projection_id"], acme["accepted_revision_id"]
        )

        payload = self.read("typed_relationship")
        self.assertEqual(payload["row_count"], 1)
        row = payload["rows"][0]
        self.assertEqual(row["relationship_id"], str(edge.id))
        self.assertEqual(row["relationship_type"], "competes_with")
        self.assertEqual(row["object_type"], "company_research")
        self.assertEqual(row["claim_type"], "research_context_fact")
        self.assertEqual(row["source"]["projection_id"], acme["projection_id"])
        self.assertEqual(row["source"]["claim_id"], acme["accepted_revision_id"])
        self.assertEqual(row["source"]["subject_ref"], "acme")
        self.assertEqual(row["target"]["projection_id"], globex["projection_id"])
        self.assertEqual(row["target"]["subject_ref"], "globex")
        self.assertEqual(row["evidence_revision_id"], acme["accepted_revision_id"])
        # The read is receipted in the store like every other knowledge read.
        receipt = KnowledgeAccessReceipt.all_objects.filter(
            organization_id=self.organization.id,
            operation="knowledge_input_typed_relationship",
        ).first()
        self.assertIsNotNone(receipt)
        self.assertEqual(payload["receipt"]["receipt_id"], str(receipt.pk))
        self.assertTrue(payload["scan_complete"])
        self.assertGreaterEqual(payload["scanned_count"], payload["row_count"])
        self.assertEqual(receipt.object_count, 1)
        self.assertEqual(receipt.result_payload["rows"][0]["relationship_id"], str(edge.id))

    def test_a_relationship_to_a_subject_outside_the_grant_is_not_returned(self):
        self.declare()
        _first, acme = self.submit_and_accept()
        _second, outside = self.submit_and_accept(
            payload=dict(FACT_PAYLOAD, subject_ref="initech"), object_type="account"
        )
        self.relation(
            acme["projection_id"], outside["projection_id"], acme["accepted_revision_id"]
        )
        payload = self.read("typed_relationship")
        self.assertEqual(payload["row_count"], 0)

    # -- 6. the store's own refusals ---------------------------------------

    def test_an_empty_allow_list_is_refused_rather_than_read_as_everything(self):
        self.declare()
        self.submit_and_accept()
        with self.scope(), self.assertRaises(
            input_bindings.KnowledgeInputBindingRefused
        ) as caught:
            input_bindings.read_accepted_fact(
                {
                    "organization_id": str(self.organization.id),
                    "object_types": [],
                    "claim_types": ["research_context_fact"],
                    "limit": 20,
                    "requested_by": str(self.admin_user.pk),
                }
            )
        self.assertIn("object_types", str(caught.exception))

    def test_a_naive_observed_at_is_refused(self):
        envelope = {
            "organization_id": str(self.organization.id),
            "binding": {"key": "research_fact_intake", "version": "v1"},
            "surface_key": "brain_training",
            "provider_key": "research_record_evidence",
            "object_type": "company_research",
            "claim_type": "",
            "source_ref": "research-record:5",
            "payload": dict(FACT_PAYLOAD),
            "payload_hash": "",
            "observed_at": "2026-12-04T14:00:00",
            "idempotency_key": f"direct-{uuid.uuid4()}",
            "submitted_by": str(self.admin_user.pk),
            "request_id": "direct",
        }
        with self.scope(), self.assertRaises(
            input_bindings.KnowledgeInputBindingRefused
        ) as caught:
            input_bindings.deliver_intake(envelope)
        self.assertIn("timezone", str(caught.exception))

    # -- 7. outcome observers ----------------------------------------------

    def outcome_envelope(self, **overrides) -> dict[str, Any]:
        envelope: dict[str, Any] = {
            "organization_id": str(self.organization.id),
            "authoritative_outcome_ref": f"research-run:{uuid.uuid4()}",
            "idempotency_key": f"outcome-{uuid.uuid4()}",
            "occurred_at": "2026-12-04T14:00:00Z",
            "payload": {"status": "completed", "stage_count": 3},
            "requested_by": str(self.admin_user.pk),
            "request_id": f"outcome-{uuid.uuid4()}",
        }
        envelope.update(overrides)
        return envelope

    def test_the_outcome_observer_records_a_real_observation(self):
        envelope = self.outcome_envelope()
        with self.scope():
            result = ports.observe_outcome("research_run_outcome", envelope)
        self.assertFalse(result["activates_knowledge"])
        observation = KnowledgeOutcomeObservation.all_objects.get(
            organization_id=self.organization.id, id=result["observation_id"]
        )
        self.assertEqual(observation.observer_key, "research_run_outcome")
        self.assertEqual(observation.authoritative_ledger, "research_run")
        self.assertEqual(
            observation.authoritative_outcome_ref, envelope["authoritative_outcome_ref"]
        )
        self.assertFalse(observation.activates_knowledge)
        self.assertEqual(result["outcome_ref"], result["observation_id"])

    def test_a_repeated_outcome_replays_the_same_observation(self):
        envelope = self.outcome_envelope()
        with self.scope():
            first = ports.observe_outcome("research_run_outcome", envelope)
            second = ports.observe_outcome("research_run_outcome", envelope)
        self.assertEqual(first["observation_id"], second["observation_id"])
        self.assertEqual(
            KnowledgeOutcomeObservation.all_objects.filter(
                organization_id=self.organization.id
            ).count(),
            1,
        )

    def test_an_unwired_observer_key_is_refused_by_name(self):
        with self.scope(), self.assertRaises(ports.KnowledgeInputsUnavailable):
            ports.observe_outcome("no_such_observer", self.outcome_envelope())

    def test_an_observer_envelope_naming_another_contract_is_refused(self):
        with self.scope(), self.assertRaises(
            input_bindings.KnowledgeInputBindingRefused
        ) as caught:
            ports.observe_outcome(
                "research_run_outcome",
                self.outcome_envelope(observer_key="integration_sync_outcome"),
            )
        self.assertIn("integration_sync_outcome", str(caught.exception))

    # -- 8. the boundary's own refusals still hold -------------------------

    def test_a_read_after_revocation_is_refused_before_the_store_is_asked(self):
        from knowledge_inputs.service import revoke_output_binding

        self.declare()
        self.submit_and_accept()
        with self.scope():
            revoke_output_binding(
                self.boundary_context("declare"),
                binding_key="research_fact_read",
                reason="pilot ended",
            )
            from knowledge_inputs.service import BindingRevoked

            with self.assertRaises(BindingRevoked):
                read_outputs(
                    self.boundary_context("read"),
                    binding_key="research_fact_read",
                    kind="accepted_fact",
                )

    def test_a_narrowed_read_asks_the_store_only_for_the_binding_grants(self):
        self.declare()
        self.submit_and_accept()
        self.submit_and_accept(
            payload=dict(FACT_PAYLOAD, subject_ref="globex"), object_type="account"
        )
        payload = self.read("accepted_fact", object_types=["company_research"])
        self.assertEqual(payload["row_count"], 1)
        self.assertEqual(payload["rows"][0]["object_type"], "company_research")
        self.assertLessEqual(
            {row["object_type"] for row in payload["rows"]}, {"company_research"}
        )
        self.assertLessEqual(
            {row["claim_type"] for row in payload["rows"]}, {"research_context_fact"}
        )
        # Nothing was invented and nothing was widened: every row is a stored
        # accepted revision of this organization.
        for row in payload["rows"]:
            self.assertTrue(
                AcceptedKnowledgeRevision.all_objects.filter(
                    organization_id=self.organization.id, id=row["claim_id"]
                ).exists()
            )
