"""Parity of the extracted registry contributions with their source declarations.

These assertions are the extraction's contract. The source tree declared the
contracts below in ``ai_learning/knowledge_registry.py``,
``integrations/knowledge_registry.py`` and ``research_tables/knowledge_registry.py``;
every key, version, owner surface, object type, authority identifier, freshness
window, risk class, authority type and ledger name is pinned here, because each of
them is folded into an organization's registry version pins or into a routing
decision in ``organization_knowledge``. A rename would not fail a feature test --
it would silently unpin evidence for organizations configured against the old key.
"""

from django.test import SimpleTestCase

from organization_knowledge.registries import (
    KnowledgeRegistryConflict,
    KnowledgeRegistryError,
    OrganizationKnowledgeRegistry,
    knowledge_registry,
)

from knowledge_inputs.contributions import (
    BRAIN_TRAINING_SURFACE,
    CONTRIBUTIONS_BY_SURFACE,
    INTEGRATIONS_SURFACE,
    INTEGRATION_KNOWLEDGE_CONTRIBUTION,
    INTERACTION_CLAIM_TYPES,
    INTERACTION_KNOWLEDGE_CONTRIBUTION,
    KNOWLEDGE_INPUTS_CONTRIBUTION,
    RESEARCH_CLAIM_TYPES,
    RESEARCH_KNOWLEDGE_CONTRIBUTION,
    cross_check,
    register_knowledge_input_contributions,
    registered_provider_keys,
)


class InteractionContributionParityTests(SimpleTestCase):
    def test_provider_contract_is_the_source_one(self):
        provider = INTERACTION_KNOWLEDGE_CONTRIBUTION.providers[0]

        self.assertEqual(provider.key, "interaction_record_evidence")
        self.assertEqual(provider.version, "v1")
        self.assertEqual(provider.owner_surface, BRAIN_TRAINING_SURFACE)
        self.assertEqual(provider.object_types, ("conversation_transcript",))
        # Order is the declaration's own; ordered comparison keeps a reordering
        # from passing as a no-op, because the registry preserves it.
        self.assertEqual(
            provider.authority_identifiers, ("transcript_revision_id", "subject_ref")
        )
        self.assertEqual(provider.freshness_seconds, 31_536_000)

    def test_five_low_risk_claim_types_with_one_policy_and_one_publisher(self):
        contribution = INTERACTION_KNOWLEDGE_CONTRIBUTION

        self.assertEqual(
            tuple(claim.key for claim in contribution.claim_types),
            (
                "decision_rationale",
                "objection_raised",
                "commitment_made",
                "escalation_reason",
                "next_step_stated",
            ),
        )
        self.assertEqual({claim.risk_class for claim in contribution.claim_types}, {"low"})
        authority = contribution.authorities[0]
        self.assertEqual(authority.key, "interaction_evidence_policy")
        self.assertEqual(authority.authority_type, "deterministic_policy")
        self.assertEqual(authority.claim_types, INTERACTION_CLAIM_TYPES)
        publisher = contribution.publishers[0]
        self.assertEqual(publisher.key, "interaction_memory_publisher")
        self.assertEqual(publisher.authority_keys, ("interaction_evidence_policy",))
        self.assertEqual(publisher.claim_types, INTERACTION_CLAIM_TYPES)
        self.assertEqual(publisher.invalidation_version, "v1")
        self.assertEqual(contribution.observers, ())


class IntegrationContributionParityTests(SimpleTestCase):
    def test_crm_and_outcome_providers(self):
        providers = {
            provider.key: provider for provider in INTEGRATION_KNOWLEDGE_CONTRIBUTION.providers
        }

        self.assertEqual(sorted(providers), ["crm_record_evidence", "integration_outcome_evidence"])
        crm = providers["crm_record_evidence"]
        self.assertEqual(crm.object_types, ("account", "contact", "engagement"))
        self.assertEqual(crm.authority_identifiers, ("provider_record_id", "verified_email"))
        self.assertEqual(crm.freshness_seconds, 3600)
        outcome = providers["integration_outcome_evidence"]
        self.assertEqual(outcome.object_types, ("data_movement_event",))
        self.assertEqual(outcome.authority_identifiers, ("event_id", "provider_key"))
        self.assertEqual(outcome.freshness_seconds, 31_536_000)
        self.assertEqual({provider.owner_surface for provider in providers.values()}, {INTEGRATIONS_SURFACE})

    def test_terminal_outcome_claim_route_and_ledger(self):
        contribution = INTEGRATION_KNOWLEDGE_CONTRIBUTION

        self.assertEqual([claim.key for claim in contribution.claim_types], ["integration_terminal_outcome"])
        self.assertEqual(contribution.claim_types[0].risk_class, "low")
        authority = contribution.authorities[0]
        self.assertEqual(authority.key, "integration_outcome_policy")
        self.assertEqual(authority.authority_type, "deterministic_policy")
        publisher = contribution.publishers[0]
        self.assertEqual(publisher.key, "integration_outcome_publisher")
        self.assertEqual(publisher.authority_keys, ("integration_outcome_policy",))
        observer = contribution.observers[0]
        self.assertEqual(observer.key, "integration_sync_outcome")
        self.assertEqual(observer.authoritative_ledger, "data_movement_event")
        self.assertEqual(observer.owner_surface, INTEGRATIONS_SURFACE)


class ResearchContributionParityTests(SimpleTestCase):
    def test_two_providers_with_their_owned_identifiers(self):
        providers = {
            provider.key: provider for provider in RESEARCH_KNOWLEDGE_CONTRIBUTION.providers
        }

        self.assertEqual(sorted(providers), ["research_outcome_evidence", "research_record_evidence"])
        record = providers["research_record_evidence"]
        self.assertEqual(record.object_types, ("company_research", "contact_research"))
        self.assertEqual(record.authority_identifiers, ("source_record_id", "verified_domain"))
        self.assertEqual(record.freshness_seconds, 86400)
        outcome = providers["research_outcome_evidence"]
        self.assertEqual(outcome.object_types, ("research_stage_result",))
        self.assertEqual(outcome.authority_identifiers, ("stage_result_id", "run_id"))

    def test_claim_risk_classes_and_the_three_authorities(self):
        contribution = RESEARCH_KNOWLEDGE_CONTRIBUTION
        risk = {claim.key: claim.risk_class for claim in contribution.claim_types}

        self.assertEqual(
            risk,
            {
                "research_context_fact": "low",
                "research_stage_outcome": "low",
                "research_eligibility_verdict": "high",
            },
        )
        authorities = {authority.key: authority for authority in contribution.authorities}
        self.assertEqual(
            {key: authority.authority_type for key, authority in authorities.items()},
            {
                "research_context_policy": "deterministic_policy",
                "research_eligibility_authority": "domain_module",
                "research_outcome_policy": "deterministic_policy",
            },
        )
        self.assertEqual(
            authorities["research_eligibility_authority"].claim_types,
            ("research_eligibility_verdict",),
        )

    def test_publisher_covers_every_claim_type_and_observer_names_the_run_ledger(self):
        contribution = RESEARCH_KNOWLEDGE_CONTRIBUTION
        publisher = contribution.publishers[0]

        self.assertEqual(publisher.key, "research_accepted_publisher")
        self.assertEqual(publisher.claim_types, RESEARCH_CLAIM_TYPES)
        self.assertEqual(
            set(publisher.authority_keys),
            {"research_context_policy", "research_eligibility_authority", "research_outcome_policy"},
        )
        self.assertEqual(contribution.observers[0].authoritative_ledger, "research_run")


class RegistrationTests(SimpleTestCase):
    def test_merged_contribution_is_the_union_of_the_surfaces(self):
        expected = {
            contract.key
            for contribution in CONTRIBUTIONS_BY_SURFACE.values()
            for contract in contribution.providers
        }
        self.assertEqual(
            {contract.key for contract in KNOWLEDGE_INPUTS_CONTRIBUTION.providers}, expected
        )
        self.assertEqual(
            registered_provider_keys(),
            (
                "crm_record_evidence",
                "integration_outcome_evidence",
                "interaction_record_evidence",
                "research_outcome_evidence",
                "research_record_evidence",
            ),
        )

    def test_registration_is_idempotent_and_validates_the_registry(self):
        registry = OrganizationKnowledgeRegistry()

        first = register_knowledge_input_contributions(registry)
        second = register_knowledge_input_contributions(registry)

        self.assertIs(first, second)
        self.assertEqual(len(registry.providers), 5)
        self.assertEqual(len(registry.claim_types), 9)
        self.assertEqual(len(registry.authorities), 5)
        self.assertEqual(len(registry.publishers), 3)
        self.assertEqual(len(registry.observers), 2)
        registry.validate()

    def test_the_process_registry_carries_them_after_app_startup(self):
        # ``AppConfig.ready`` ran when the test app registry was populated; the
        # point of this arm is that startup, not a test, is what registers them.
        self.assertIn("interaction_record_evidence", knowledge_registry.providers)
        self.assertIn("research_accepted_publisher", knowledge_registry.publishers)
        self.assertIn("integration_sync_outcome", knowledge_registry.observers)
        self.assertIn("research_stage_outcome", knowledge_registry.claim_types)

    def test_a_conflicting_reregistration_is_refused_and_rolled_back(self):
        registry = OrganizationKnowledgeRegistry()
        register_knowledge_input_contributions(registry)

        with self.assertRaises(KnowledgeRegistryConflict):
            registry.register(
                type(KNOWLEDGE_INPUTS_CONTRIBUTION)(
                    providers=(
                        type(KNOWLEDGE_INPUTS_CONTRIBUTION.providers[0])(
                            key="crm_record_evidence",
                            version="v2",
                            owner_surface=INTEGRATIONS_SURFACE,
                            object_types=("account",),
                            authority_identifiers=("provider_record_id",),
                            freshness_seconds=3600,
                        ),
                    )
                )
            )

        # The failed registration changed nothing: the contract still reads v1.
        self.assertEqual(registry.providers["crm_record_evidence"].version, "v1")

    def test_two_surfaces_declaring_one_key_are_named_as_disagreeing(self):
        registry = OrganizationKnowledgeRegistry()
        register_knowledge_input_contributions(registry)
        # A second surface re-owning a contributed key is the case
        # ``OrganizationKnowledgeRegistry.register`` cannot distinguish: the
        # contracts are equal, so nothing conflicts, yet two surfaces now claim it.
        registry.providers["crm_record_evidence"] = type(
            KNOWLEDGE_INPUTS_CONTRIBUTION.providers[0]
        )(
            key="crm_record_evidence",
            version="v1",
            owner_surface=BRAIN_TRAINING_SURFACE,
            object_types=("account", "contact", "engagement"),
            authority_identifiers=("provider_record_id", "verified_email"),
            freshness_seconds=3600,
        )

        with self.assertRaises(KnowledgeRegistryConflict) as caught:
            cross_check(registry)

        message = str(caught.exception)
        self.assertIn("evidence provider 'crm_record_evidence'", message)
        self.assertIn(BRAIN_TRAINING_SURFACE, message)

    def test_every_contributed_route_satisfies_the_registry_rules(self):
        registry = OrganizationKnowledgeRegistry()
        register_knowledge_input_contributions(registry)

        for publisher in registry.publishers.values():
            for claim_type in publisher.claim_types:
                owners = [
                    key
                    for key in publisher.authority_keys
                    if claim_type in registry.authorities[key].claim_types
                ]
                self.assertTrue(owners, f"{publisher.key} cannot activate {claim_type}")
                claim = registry.claim_types[claim_type]
                if claim.risk_class == "high":
                    self.assertTrue(
                        any(
                            registry.authorities[key].authority_type in {"domain_module", "human"}
                            for key in owners
                        ),
                        f"{claim_type} is high risk without a qualifying authority",
                    )

    def test_research_fact_claims_keep_the_registered_interpretation_family(self):
        registry = OrganizationKnowledgeRegistry()
        register_knowledge_input_contributions(registry)

        # The family is registered by Organization Knowledge, not by this app; the
        # claim type picks it up by default and must not lose it here.
        self.assertEqual(
            registry.claim_types["research_context_fact"].interpretation, "research_fact"
        )
        self.assertEqual(registry.claim_types["integration_terminal_outcome"].interpretation, "")

    def test_an_unregistered_publisher_reference_is_still_refused(self):
        registry = OrganizationKnowledgeRegistry()

        with self.assertRaises(KnowledgeRegistryError):
            registry.register(
                type(KNOWLEDGE_INPUTS_CONTRIBUTION)(
                    publishers=INTEGRATION_KNOWLEDGE_CONTRIBUTION.publishers,
                )
            )
