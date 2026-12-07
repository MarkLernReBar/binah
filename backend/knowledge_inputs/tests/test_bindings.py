"""What a declared binding is allowed to say.

Every refusal here names the field it refuses. That is the whole value of the
layer: a client whose provider key is misspelled must learn WHICH key is unknown
before its first submission, not discover it as a zero-row read a week later.
"""

from django.test import SimpleTestCase

from organization_knowledge.registries import OrganizationKnowledgeRegistry

from knowledge_inputs.bindings import (
    OUTPUT_KINDS,
    BindingDeclarationError,
    InputBindingDeclaration,
    OutputBindingDeclaration,
    input_declaration_from_payload,
    normalize_key,
    normalize_relationship_types,
    normalize_version,
    output_declaration_from_payload,
    publisher_for_claim_type,
)
from knowledge_inputs.contributions import (
    INTEGRATIONS_SURFACE,
    register_knowledge_input_contributions,
)


def _registry() -> OrganizationKnowledgeRegistry:
    registry = OrganizationKnowledgeRegistry()
    register_knowledge_input_contributions(registry)
    return registry


INTERACTION_INPUT = {
    "key": "call_transcript_intake",
    "version": "v1",
    "surface_key": "brain_training",
    "provider_keys": ["interaction_record_evidence"],
    "object_types": ["conversation_transcript"],
    "claim_types": ["decision_rationale", "next_step_stated"],
}

RESEARCH_OUTPUT = {
    "key": "research_fact_read",
    "version": "v1",
    "surface_key": "brain_training",
    "output_kinds": ["accepted_fact", "grounded_brief"],
    "object_types": ["company_research", "contact_research"],
    "claim_types": ["research_context_fact"],
    "grounding_provider_keys": ["research_record_evidence"],
}


class KeyShapeTests(SimpleTestCase):
    def test_keys_and_versions_use_the_registry_rules(self):
        self.assertEqual(normalize_key(" Call_Transcript_Intake ", "key"), "call_transcript_intake")
        self.assertEqual(normalize_version("V2"), "v2")
        for bad in ("no", "starts_with_digit_1x"[:1], "has space", ""):
            with self.assertRaises(BindingDeclarationError):
                normalize_key(bad, "key")
        for bad in ("1", "v0", "version1", ""):
            with self.assertRaises(BindingDeclarationError):
                normalize_version(bad)


class InputDeclarationTests(SimpleTestCase):
    def test_a_complete_declaration_validates_against_the_registry(self):
        declaration = input_declaration_from_payload(INTERACTION_INPUT, _registry())

        self.assertEqual(declaration.key, "call_transcript_intake")
        self.assertEqual(declaration.provider_keys, ("interaction_record_evidence",))
        self.assertEqual(declaration.claim_types, ("decision_rationale", "next_step_stated"))

    def test_an_unregistered_provider_is_refused_by_name(self):
        payload = {**INTERACTION_INPUT, "provider_keys": ["imaginary_evidence"]}

        with self.assertRaises(BindingDeclarationError) as caught:
            input_declaration_from_payload(payload, _registry())

        self.assertIn("imaginary_evidence", str(caught.exception))

    def test_an_object_type_no_declared_provider_publishes_is_refused(self):
        payload = {**INTERACTION_INPUT, "object_types": ["conversation_transcript", "invoice"]}

        with self.assertRaises(BindingDeclarationError) as caught:
            input_declaration_from_payload(payload, _registry())

        self.assertIn("invoice", str(caught.exception))

    def test_an_unregistered_claim_type_is_refused(self):
        payload = {**INTERACTION_INPUT, "claim_types": ["decision_rationale", "invented_claim"]}

        with self.assertRaises(BindingDeclarationError) as caught:
            input_declaration_from_payload(payload, _registry())

        self.assertIn("invented_claim", str(caught.exception))

    def test_a_claim_type_no_publisher_accepts_for_the_surface_is_refused(self):
        # ``research_context_fact`` is accepted by ``research_accepted_publisher``,
        # whose owner surface is brain_training; naming an integration surface makes
        # the route unresolvable.
        payload = {
            "key": "cross_surface_claim",
            "version": "v1",
            "surface_key": INTEGRATIONS_SURFACE,
            "provider_keys": ["research_record_evidence"],
            "object_types": ["company_research"],
            "claim_types": ["research_context_fact"],
        }

        with self.assertRaises(BindingDeclarationError) as caught:
            input_declaration_from_payload(payload, _registry())

        self.assertIn("no registered publisher", str(caught.exception))

    def test_a_high_risk_claim_is_admissible_only_with_its_domain_authority(self):
        registry = _registry()
        # ``research_eligibility_verdict`` is HIGH risk; its registered authority is
        # a domain module, so the declaration passes -- proving the rule admits the
        # qualified route rather than refusing every high-risk claim.
        payload = {
            "key": "eligibility_intake",
            "version": "v1",
            "surface_key": "brain_training",
            "provider_keys": ["research_record_evidence"],
            "object_types": ["company_research"],
            "claim_types": ["research_eligibility_verdict"],
        }
        input_declaration_from_payload(payload, registry)

        # Remove the qualifying authority and the same declaration is refused by
        # name, which is the arm that matters: risk class is enforced, not recorded.
        registry.authorities["research_eligibility_authority"] = type(
            registry.authorities["research_context_policy"]
        )(
            key="research_eligibility_authority",
            version="v1",
            authority_type="deterministic_policy",
            owner_surface="brain_training",
            claim_types=("research_eligibility_verdict",),
        )
        with self.assertRaises(BindingDeclarationError) as caught:
            input_declaration_from_payload(payload, registry)
        self.assertIn("high risk", str(caught.exception))

    def test_a_publisher_naming_an_unregistered_authority_is_refused_by_name(self):
        registry = _registry()
        registry.publishers["interaction_memory_publisher"] = type(
            registry.publishers["interaction_memory_publisher"]
        )(
            key="interaction_memory_publisher",
            version="v1",
            owner_surface="brain_training",
            claim_types=("decision_rationale",),
            authority_keys=("retired_policy",),
            invalidation_version="v1",
        )
        registry.authorities.pop("interaction_evidence_policy")

        with self.assertRaises(BindingDeclarationError) as caught:
            input_declaration_from_payload(
                {**INTERACTION_INPUT, "claim_types": ["decision_rationale"]}, registry
            )

        self.assertIn("retired_policy", str(caught.exception))

    def test_declaration_dataclass_is_the_only_shape_the_payload_can_produce(self):
        declaration = input_declaration_from_payload(INTERACTION_INPUT, _registry())

        self.assertIsInstance(declaration, InputBindingDeclaration)
        self.assertEqual(declaration.validate(_registry()), declaration)

    def test_publisher_resolution_prefers_the_exact_publisher_key(self):
        registry = _registry()

        publisher = publisher_for_claim_type(
            registry, "integration_terminal_outcome", INTEGRATIONS_SURFACE
        )
        direct = publisher_for_claim_type(
            registry, "integration_terminal_outcome", "integration_outcome_publisher"
        )

        self.assertEqual(publisher.key, "integration_outcome_publisher")
        self.assertIs(direct, publisher)


class OutputDeclarationTests(SimpleTestCase):
    def test_a_grounded_fact_and_brief_declaration_validates(self):
        declaration = output_declaration_from_payload(RESEARCH_OUTPUT, _registry())

        self.assertEqual(declaration.output_kinds, ("accepted_fact", "grounded_brief"))
        self.assertEqual(declaration.grounding_provider_keys, ("research_record_evidence",))

    def test_an_unknown_output_kind_is_refused_as_not_a_governed_read(self):
        payload = {**RESEARCH_OUTPUT, "output_kinds": ["raw_evidence"]}

        with self.assertRaises(BindingDeclarationError) as caught:
            output_declaration_from_payload(payload, _registry())

        self.assertIn("raw_evidence", str(caught.exception))

    def test_a_grounded_brief_without_grounding_providers_is_refused(self):
        payload = dict(RESEARCH_OUTPUT)
        payload.pop("grounding_provider_keys")

        with self.assertRaises(BindingDeclarationError) as caught:
            output_declaration_from_payload(payload, _registry())

        self.assertIn("ground", str(caught.exception))

    def test_grounding_providers_without_a_brief_read_are_refused(self):
        payload = {**RESEARCH_OUTPUT, "output_kinds": ["accepted_fact"]}

        with self.assertRaises(BindingDeclarationError) as caught:
            output_declaration_from_payload(payload, _registry())

        self.assertIn("without a grounded_brief read", str(caught.exception))

    def test_typed_relationship_reads_name_their_predicates(self):
        payload = {
            "key": "relationship_read",
            "version": "v1",
            "surface_key": "brain_training",
            "output_kinds": ["typed_relationship"],
            "object_types": ["company_research"],
            "claim_types": ["research_context_fact"],
            "relationship_types": ["competes_with", "partners_with"],
        }

        declaration = output_declaration_from_payload(payload, _registry())

        self.assertEqual(declaration.relationship_types, ("competes_with", "partners_with"))

    def test_a_typed_relationship_read_without_predicates_is_refused(self):
        payload = {
            "key": "relationship_read",
            "version": "v1",
            "surface_key": "brain_training",
            "output_kinds": ["typed_relationship"],
            "object_types": ["company_research"],
            "claim_types": ["research_context_fact"],
        }

        with self.assertRaises(BindingDeclarationError) as caught:
            output_declaration_from_payload(payload, _registry())

        self.assertIn("at least one relationship type", str(caught.exception))

    def test_an_invented_predicate_is_refused_by_the_ontology(self):
        payload = {
            "key": "relationship_read",
            "version": "v1",
            "surface_key": "brain_training",
            "output_kinds": ["typed_relationship"],
            "object_types": ["company_research"],
            "claim_types": ["research_context_fact"],
            "relationship_types": ["secretly_loves"],
        }

        with self.assertRaises(BindingDeclarationError) as caught:
            output_declaration_from_payload(payload, _registry())

        self.assertIn("secretly_loves", str(caught.exception))

    def test_a_tenant_predicate_asks_for_its_core_parent_instead_of_passing(self):
        with self.assertRaises(BindingDeclarationError) as caught:
            normalize_relationship_types(["tenant:strategic_ally"])

        # The ontology's own refusal names the core parent a tenant term needs; the
        # binding does not restate it in different words, so a reader who compares
        # the two vocabularies sees one message.
        self.assertIn("must name a core parent", str(caught.exception))
        self.assertIn("partners_with", str(caught.exception))

    def test_every_governed_output_kind_is_declared_in_one_place(self):
        self.assertEqual(
            OUTPUT_KINDS, ("accepted_fact", "grounded_brief", "typed_relationship")
        )
        self.assertIsInstance(
            OutputBindingDeclaration(
                key="x_read",
                version="v1",
                surface_key="brain_training",
                output_kinds=("accepted_fact",),
                object_types=("company_research",),
                claim_types=("research_context_fact",),
            ).validate(_registry()),
            OutputBindingDeclaration,
        )
