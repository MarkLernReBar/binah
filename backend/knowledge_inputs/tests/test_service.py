"""The governed operations against a real database.

WHAT THESE PROVE: a binding declares once and revokes by appending; a submission
outside the active binding never reaches the store; a retry lands once; another
organization's binding is not this organization's; and a governed read verifies
the store's answer instead of trusting it.

WHAT THEY DO NOT PROVE: that Organization Knowledge persists an envelope -- that
belongs to its own suite, and here the port is a recorder. ``test_ports.py`` states
the seam and its fail-closed state.
"""

from __future__ import annotations

import uuid

from django.utils import timezone

from knowledge_inputs import ports
from knowledge_inputs.bindings import BindingDeclarationError
from knowledge_inputs.models import (
    KnowledgeBindingStatus,
    KnowledgeInputBinding,
    KnowledgeInputEvent,
    KnowledgeOutputBinding,
)
from knowledge_inputs.service import (
    BindingNotDeclared,
    BindingRevoked,
    InputRequestContext,
    KnowledgeInputsAuthorizationError,
    KnowledgeInputsConflict,
    KnowledgeInputsScopeError,
    OutputRefused,
    SubmissionRefused,
    current_bindings,
    declare_input_binding,
    revoke_input_binding,
    submit_input,
)
from knowledge_inputs.tests.support import (
    INTERACTION_DECLARATION,
    OUTPUT_DECLARATION,
    BoundOrganizationTestCase,
    organization_test_scope,
)
from users.tests.factories import make_member


class DeclarationTests(BoundOrganizationTestCase):
    def test_declaring_writes_one_active_revision(self):
        payload = self.declare()

        self.assertEqual(payload["binding_key"], "call_transcript_intake")
        self.assertEqual(payload["revision"], 1)
        self.assertEqual(payload["status"], KnowledgeBindingStatus.ACTIVE)
        self.assertEqual(payload["surface_key"], "brain_training")
        self.assertEqual(payload["decided_by"], "system:admin")
        self.assertEqual(payload["claim_types"], ["decision_rationale", "next_step_stated"])

    def test_redeclaring_identical_content_does_not_grow_the_history(self):
        first = self.declare()
        second = self.declare()

        self.assertEqual(first["revision"], second["revision"])
        self.assertEqual(first["decision_receipt_ref"], second["decision_receipt_ref"])
        rows = KnowledgeInputBinding.all_objects.filter(organization=self.organization)
        self.assertEqual(rows.count(), 1)

    def test_widening_a_binding_appends_a_revision(self):
        self.declare()
        widened = self.declare({**INTERACTION_DECLARATION, "claim_types": ["decision_rationale"]})

        self.assertEqual(widened["revision"], 2)
        rows = KnowledgeInputBinding.all_objects.filter(
            organization=self.organization, binding_key="call_transcript_intake"
        ).order_by("revision")
        self.assertEqual([row.revision for row in rows], [1, 2])
        self.assertEqual(rows.last().claim_types, ["decision_rationale"])

    def test_revocation_appends_the_revoking_decision_and_is_idempotent(self):
        self.declare()
        context = InputRequestContext.from_system_principal(
            organization=self.organization,
            actor_id="system:admin",
            action="declare",
            purpose="revoke",
            request_id=f"revoke:{uuid.uuid4()}",
        )
        with organization_test_scope(self.organization):
            revoked = revoke_input_binding(
                context, binding_key="call_transcript_intake", reason="surface retired"
            )
            again = revoke_input_binding(
                context, binding_key="call_transcript_intake", reason="surface retired"
            )

        self.assertEqual(revoked["status"], KnowledgeBindingStatus.REVOKED)
        self.assertEqual(revoked["revision"], 2)
        self.assertEqual(again["revision"], 2)
        self.assertEqual(
            KnowledgeInputBinding.all_objects.filter(
                organization=self.organization, binding_key="call_transcript_intake"
            ).count(),
            2,
        )

    def test_an_inadmissible_declaration_writes_nothing(self):
        context = InputRequestContext.from_system_principal(
            organization=self.organization,
            actor_id="system:admin",
            action="declare",
            purpose="bad declaration",
            request_id=f"declare:{uuid.uuid4()}",
        )
        with organization_test_scope(self.organization):
            with self.assertRaises(BindingDeclarationError):
                declare_input_binding(
                    context, {**INTERACTION_DECLARATION, "provider_keys": ["imaginary_evidence"]}
                )

        self.assertFalse(
            KnowledgeInputBinding.all_objects.filter(organization=self.organization).exists()
        )

    def test_a_member_context_cannot_declare(self):
        self.organization2, self.member_user, _p, _m = make_member(role="user")
        context = InputRequestContext.from_system_principal(
            organization=self.organization,
            actor_id="system:member",
            action="read",
            purpose="member attempting a declaration",
            request_id=f"declare:{uuid.uuid4()}",
        )
        with organization_test_scope(self.organization):
            with self.assertRaises(KnowledgeInputsAuthorizationError):
                declare_input_binding(context, INTERACTION_DECLARATION)

    def test_current_bindings_answer_the_newest_decision_per_key(self):
        self.declare()
        self.declare_output()
        context = InputRequestContext.from_system_principal(
            organization=self.organization,
            actor_id="system:reader",
            action="read",
            purpose="list bindings",
            request_id=f"list:{uuid.uuid4()}",
        )
        with organization_test_scope(self.organization):
            payload = current_bindings(context)

        self.assertEqual([row["binding_key"] for row in payload["input_bindings"]], ["call_transcript_intake"])
        self.assertEqual([row["binding_key"] for row in payload["output_bindings"]], ["research_fact_read"])
        self.assertEqual(payload["output_bindings"][0]["output_kinds"], OUTPUT_DECLARATION["output_kinds"])


class SubmissionTests(BoundOrganizationTestCase):
    def test_a_bound_submission_reaches_the_store_once_and_is_ledgered(self):
        self.declare()

        payload = self.submit()

        self.assertEqual(self.intake.envelope_count, 1)
        envelope = self.intake.envelopes[0]
        self.assertEqual(envelope["provider_key"], "interaction_record_evidence")
        self.assertEqual(envelope["claim_type"], "decision_rationale")
        self.assertEqual(envelope["surface_key"], "brain_training")
        self.assertEqual(envelope["binding"], {"key": "call_transcript_intake", "version": "v1"})
        self.assertEqual(envelope["organization_id"], str(self.organization.id))
        self.assertEqual(payload["canonical_refs"]["revision_id"], str(self.intake.revision_id))
        self.assertFalse(payload["activates_knowledge"])
        self.assertEqual(
            KnowledgeInputEvent.all_objects.filter(organization=self.organization).count(), 1
        )

    def test_a_submission_without_a_binding_is_refused(self):
        with self.assertRaises(BindingNotDeclared) as caught:
            self.submit()

        self.assertIn("call_transcript_intake", str(caught.exception))
        self.assertEqual(self.intake.envelope_count, 0)

    def test_a_revoked_binding_refuses_submission(self):
        self.declare()
        context = InputRequestContext.from_system_principal(
            organization=self.organization,
            actor_id="system:admin",
            action="declare",
            purpose="revoke",
            request_id=f"revoke:{uuid.uuid4()}",
        )
        with organization_test_scope(self.organization):
            revoke_input_binding(context, binding_key="call_transcript_intake", reason="retired")

        with self.assertRaises(BindingRevoked):
            self.submit()
        self.assertEqual(self.intake.envelope_count, 0)

    def test_a_provider_outside_the_binding_is_refused_by_name(self):
        self.declare()

        with self.assertRaises(SubmissionRefused) as caught:
            self.submit(provider_key="crm_record_evidence")

        self.assertIn("crm_record_evidence", str(caught.exception))
        self.assertIn("interaction_record_evidence", str(caught.exception))
        self.assertEqual(self.intake.envelope_count, 0)

    def test_an_object_type_outside_the_binding_is_refused(self):
        self.declare()

        with self.assertRaises(SubmissionRefused) as caught:
            self.submit(object_type="account")

        self.assertIn("account", str(caught.exception))
        self.assertEqual(self.intake.envelope_count, 0)

    def test_a_claim_type_outside_the_binding_is_refused(self):
        self.declare()

        with self.assertRaises(SubmissionRefused) as caught:
            self.submit(claim_type="commitment_made")

        self.assertIn("commitment_made", str(caught.exception))

    def test_a_retry_of_the_same_submission_lands_once(self):
        self.declare()

        first = self.submit()
        second = self.submit()

        self.assertEqual(first["submission_id"], second["submission_id"])
        # The recorded timestamp is what a retry reads back, because the clock the
        # retry saw is not what the ledger accepted.
        self.assertEqual(first["observed_at"], second["observed_at"])
        self.assertEqual(self.intake.envelope_count, 1)
        self.assertEqual(
            KnowledgeInputEvent.all_objects.filter(organization=self.organization).count(), 1
        )

    def test_a_reused_key_with_different_content_is_a_conflict(self):
        self.declare()
        self.submit()

        with self.assertRaises(KnowledgeInputsConflict):
            self.submit(payload={"text": "A different claim entirely."})

        self.assertEqual(self.intake.envelope_count, 1)

    def test_a_store_that_returns_no_revision_identity_is_refused(self):
        self.intake.missing_revision = True
        self.declare()

        with self.assertRaises(ports.KnowledgeInputsUnavailable):
            self.submit()

        self.assertEqual(
            KnowledgeInputEvent.all_objects.filter(organization=self.organization).count(), 0
        )


class OrganizationBoundaryTests(BoundOrganizationTestCase):
    def test_another_organizations_binding_is_not_visible_or_usable(self):
        self.declare()
        other_org, _user, _profile, _membership = make_member(role="admin")
        other_context = InputRequestContext.from_system_principal(
            organization=other_org,
            actor_id="system:other",
            action="submit",
            purpose="submit in another organization",
            request_id=f"submit:{uuid.uuid4()}",
        )

        with organization_test_scope(other_org):
            with self.assertRaises(BindingNotDeclared):
                submit_input(
                    other_context,
                    binding_key="call_transcript_intake",
                    provider_key="interaction_record_evidence",
                    object_type="conversation_transcript",
                    source_ref="transcript:1",
                    payload={"text": "x"},
                    observed_at=timezone.now(),
                    idempotency_key="other-1",
                )

        self.assertEqual(self.intake.envelope_count, 0)

    def test_a_context_for_another_organization_than_the_ambient_scope_is_refused(self):
        self.declare()
        other_org, _u, _p, _m = make_member(role="admin")
        context = InputRequestContext.from_system_principal(
            organization=other_org,
            actor_id="system:other",
            action="submit",
            purpose="mismatched scope",
            request_id=f"submit:{uuid.uuid4()}",
        )

        with organization_test_scope(self.organization):
            with self.assertRaises(KnowledgeInputsScopeError):
                submit_input(
                    context,
                    binding_key="call_transcript_intake",
                    provider_key="interaction_record_evidence",
                    object_type="conversation_transcript",
                    source_ref="transcript:1",
                    payload={"text": "x"},
                    observed_at=timezone.now(),
                    idempotency_key="mismatch-1",
                )

    def test_a_context_built_by_hand_is_refused(self):
        forged = InputRequestContext(
            organization_id=self.organization.id,
            actor_id="system:forged",
            permission_scope=("organization_knowledge:write",),
            purpose="forged",
            request_id="forged-1",
            _marker=object(),
        )
        self.declare()

        with organization_test_scope(self.organization):
            with self.assertRaises(KnowledgeInputsAuthorizationError):
                submit_input(
                    forged,
                    binding_key="call_transcript_intake",
                    provider_key="interaction_record_evidence",
                    object_type="conversation_transcript",
                    source_ref="transcript:1",
                    payload={"text": "x"},
                    observed_at=timezone.now(),
                    idempotency_key="forged-1",
                )


class GovernedReadTests(BoundOrganizationTestCase):
    def test_an_accepted_fact_read_passes_the_binding_allow_lists_to_the_reader(self):
        self.declare_output()

        payload = self.read()

        self.assertEqual(payload["kind"], "accepted_fact")
        self.assertEqual(payload["row_count"], 0)
        request = self.reader.requests[0]
        self.assertEqual(request["object_types"], ["company_research", "contact_research"])
        self.assertEqual(request["claim_types"], ["research_context_fact"])
        self.assertEqual(request["binding"]["binding_key"], "research_fact_read")
        self.assertEqual(request["grounding_provider_keys"], [])

    def test_a_kind_outside_the_binding_is_refused(self):
        self.declare_output(
            {
                **OUTPUT_DECLARATION,
                "output_kinds": ["accepted_fact"],
                "relationship_types": [],
                "grounding_provider_keys": [],
            }
        )

        with self.assertRaises(OutputRefused) as caught:
            self.read(kind="typed_relationship")

        self.assertIn("typed_relationship", str(caught.exception))

    def test_a_requested_object_type_outside_the_binding_is_refused(self):
        self.declare_output()

        with self.assertRaises(OutputRefused) as caught:
            self.read(object_types=["account"])

        self.assertIn("account", str(caught.exception))

    def test_a_requested_relationship_outside_the_binding_is_refused(self):
        self.declare_output()

        with self.assertRaises(OutputRefused) as caught:
            self.read(kind="typed_relationship", relationship_types=["partners_with"])

        self.assertIn("partners_with", str(caught.exception))

    def test_an_answer_outside_the_binding_is_refused_not_narrowed(self):
        self.declare_output()
        self.reader.rows = [{"claim_type": "research_eligibility_verdict", "object_type": "company_research"}]

        with self.assertRaises(OutputRefused) as caught:
            self.read()

        self.assertIn("research_eligibility_verdict", str(caught.exception))

    def test_an_object_type_outside_the_binding_in_the_answer_is_refused(self):
        self.declare_output()
        self.reader.rows = [{"claim_type": "research_context_fact", "object_type": "invoice"}]

        with self.assertRaises(OutputRefused) as caught:
            self.read()

        self.assertIn("invoice", str(caught.exception))

    def test_a_grounded_brief_outside_the_declared_grounding_is_refused(self):
        self.declare_output()
        self.reader.rows = [
            {
                "claim_type": "research_context_fact",
                "object_type": "company_research",
                "grounding_provider_keys": ["crm_record_evidence"],
            }
        ]

        with self.assertRaises(OutputRefused) as caught:
            self.read(kind="grounded_brief")

        self.assertIn("crm_record_evidence", str(caught.exception))

    def test_a_grounded_brief_inside_the_binding_is_returned_with_its_grounding(self):
        self.declare_output()
        self.reader.rows = [
            {
                "claim_type": "research_context_fact",
                "object_type": "company_research",
                "grounding_provider_keys": ["research_record_evidence"],
            }
        ]

        payload = self.read(kind="grounded_brief")

        self.assertEqual(payload["row_count"], 1)
        self.assertEqual(
            payload["rows"][0]["grounding_provider_keys"], ["research_record_evidence"]
        )
        self.assertEqual(
            self.reader.requests[0]["grounding_provider_keys"], ["research_record_evidence"]
        )

    def test_a_typed_relationship_read_defaults_to_the_declared_predicates(self):
        self.declare_output()
        self.reader.rows = [{"relationship_type": "competes_with"}]

        payload = self.read(kind="typed_relationship")

        self.assertEqual(payload["row_count"], 1)
        self.assertEqual(self.reader.requests[0]["relationship_types"], ["competes_with"])

    def test_an_output_read_without_a_binding_is_refused(self):
        with self.assertRaises(BindingNotDeclared):
            self.read()

    def test_output_binding_revocation_refuses_reads(self):
        self.declare_output()
        context = InputRequestContext.from_system_principal(
            organization=self.organization,
            actor_id="system:admin",
            action="declare",
            purpose="revoke output",
            request_id=f"revoke:{uuid.uuid4()}",
        )
        with organization_test_scope(self.organization):
            from knowledge_inputs.service import revoke_output_binding

            revoke_output_binding(context, binding_key="research_fact_read", reason="retired")

        with self.assertRaises(BindingRevoked):
            self.read()
        self.assertEqual(
            KnowledgeOutputBinding.all_objects.filter(status=KnowledgeBindingStatus.REVOKED).count(),
            1,
        )
        self.assertEqual(self.reader.requests, [])


class ContextMintingTests(BoundOrganizationTestCase):
    def test_a_member_request_context_carries_the_read_permission_only(self):
        self.organization, self.user, _p, _m = make_member(role="user")

        class _Request:
            pass

        request = _Request()
        request.user = self.user
        request.organization = self.organization

        context = InputRequestContext.from_authenticated_member(
            request=request, action="read", purpose="read", request_id="r-1"
        )

        self.assertEqual(context.permission_scope, ("organization_knowledge:read",))
        self.assertEqual(context.organization_id, self.organization.id)

    def test_a_non_administrator_cannot_mint_a_declaration_context(self):
        self.organization, self.user, _p, _m = make_member(role="user")

        class _Request:
            pass

        request = _Request()
        request.user = self.user
        request.organization = self.organization

        with self.assertRaises(KnowledgeInputsAuthorizationError):
            InputRequestContext.from_authenticated_member(
                request=request, action="declare", purpose="declare", request_id="r-2"
            )

    def test_a_request_with_no_organization_mints_nothing(self):
        self.organization, self.user, _p, _m = make_member(role="admin")

        class _Request:
            pass

        request = _Request()
        request.user = self.user
        request.organization = None

        with self.assertRaises(KnowledgeInputsAuthorizationError):
            InputRequestContext.from_authenticated_member(
                request=request, action="read", purpose="read", request_id="r-3"
            )
