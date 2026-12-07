"""Generic source/evidence/acceptance registrations extracted from three surfaces.

WHAT THIS FILE IS. In the source tree the contracts below lived in three
provider apps, each registering its own contribution into the shared registry at
app start:

===========================  ==========================  =====================
source module                 owner surface               what it registered
===========================  ==========================  =====================
``ai_learning/knowledge_registry.py``     ``brain_training``      one evidence provider, five
                                                                    interaction claim types,
                                                                    one policy, one publisher
``integrations/knowledge_registry.py``    ``integrations_layer``  two providers, one outcome
                                                                    claim type, one policy, one
                                                                    publisher, one observer
``research_tables/knowledge_registry.py`` ``brain_training``      two providers, three claim
                                                                    types, three authorities,
                                                                    one publisher, one observer
===========================  ==========================  =====================

Not one of those contracts is consumer-specific: a provider key names a kind of
record, a claim type names a shape of assertion, and the authority/publisher pair
names who may accept it. The client-specific material -- which company a record
belongs to, which surface label a tenant sees -- never appears here. That is why
they can be extracted whole while the consumer apps stay external.

OWNER SURFACES ARE KEPT EXACTLY AS THE SOURCE DECLARED THEM. ``owner_surface`` is
a stable key that publishers, observers and registry configuration pins are keyed
by, and :func:`organization_knowledge.platform_service_handlers._registry_configuration`
folds these keys into every organization's version pins. Renaming
``brain_training`` to something this build finds tidier would silently unpin
evidence and outcome routes for organizations configured against the source
names. The key describes which surface OWNS the contract, not which package in
this repository happens to contain the line.

WHAT THIS FILE DOES NOT DO. It registers no behaviors: the health reader and
recovery handler the source attached to ``interaction_record_evidence`` call a
domain module this build does not carry, so they are not invented here. It
imports no provider package, no ORM model and no engine record -- only the public
registry contract.
"""

from __future__ import annotations

from organization_knowledge.registries import (
    AcceptanceAuthorityContract,
    AcceptedPublisherContract,
    ClaimTypeContract,
    EvidenceProviderContract,
    KnowledgeRegistryConflict,
    OrganizationKnowledgeRegistry,
    OutcomeObserverContract,
    RegistryContribution,
    knowledge_registry,
)

#: Surface that owns interaction (conversation) evidence and the research tables.
BRAIN_TRAINING_SURFACE = "brain_training"

#: Surface that owns CRM and data-movement evidence.
INTEGRATIONS_SURFACE = "integrations_layer"

#: The five interaction claim types. Closed: a sixth is a contract change, not a
#: configuration edit.
INTERACTION_CLAIM_TYPES: tuple[str, ...] = (
    "decision_rationale",
    "objection_raised",
    "commitment_made",
    "escalation_reason",
    "next_step_stated",
)

#: The three research claim types. ``research_eligibility_verdict`` is HIGH risk,
#: so only a domain module or a person may accept it.
RESEARCH_CLAIM_TYPES: tuple[str, ...] = (
    "research_context_fact",
    "research_stage_outcome",
    "research_eligibility_verdict",
)

#: The one integration claim type.
INTEGRATION_CLAIM_TYPES: tuple[str, ...] = ("integration_terminal_outcome",)


INTERACTION_KNOWLEDGE_CONTRIBUTION = RegistryContribution(
    providers=(
        EvidenceProviderContract(
            key="interaction_record_evidence",
            version="v1",
            owner_surface=BRAIN_TRAINING_SURFACE,
            object_types=("conversation_transcript",),
            authority_identifiers=("transcript_revision_id", "subject_ref"),
            freshness_seconds=31_536_000,
        ),
    ),
    claim_types=tuple(
        ClaimTypeContract(
            key=claim_type,
            version="v1",
            risk_class="low",
            owner_surface=BRAIN_TRAINING_SURFACE,
        )
        for claim_type in INTERACTION_CLAIM_TYPES
    ),
    authorities=(
        AcceptanceAuthorityContract(
            key="interaction_evidence_policy",
            version="v1",
            authority_type="deterministic_policy",
            owner_surface=BRAIN_TRAINING_SURFACE,
            claim_types=INTERACTION_CLAIM_TYPES,
        ),
    ),
    publishers=(
        AcceptedPublisherContract(
            key="interaction_memory_publisher",
            version="v1",
            owner_surface=BRAIN_TRAINING_SURFACE,
            claim_types=INTERACTION_CLAIM_TYPES,
            authority_keys=("interaction_evidence_policy",),
            invalidation_version="v1",
        ),
    ),
)

INTEGRATION_KNOWLEDGE_CONTRIBUTION = RegistryContribution(
    providers=(
        EvidenceProviderContract(
            key="crm_record_evidence",
            version="v1",
            owner_surface=INTEGRATIONS_SURFACE,
            object_types=("account", "contact", "engagement"),
            authority_identifiers=("provider_record_id", "verified_email"),
            freshness_seconds=3600,
        ),
        EvidenceProviderContract(
            key="integration_outcome_evidence",
            version="v1",
            owner_surface=INTEGRATIONS_SURFACE,
            object_types=("data_movement_event",),
            authority_identifiers=("event_id", "provider_key"),
            freshness_seconds=31_536_000,
        ),
    ),
    claim_types=tuple(
        ClaimTypeContract(
            key=claim_type,
            version="v1",
            risk_class="low",
            owner_surface=INTEGRATIONS_SURFACE,
        )
        for claim_type in INTEGRATION_CLAIM_TYPES
    ),
    authorities=(
        AcceptanceAuthorityContract(
            key="integration_outcome_policy",
            version="v1",
            authority_type="deterministic_policy",
            owner_surface=INTEGRATIONS_SURFACE,
            claim_types=INTEGRATION_CLAIM_TYPES,
        ),
    ),
    publishers=(
        AcceptedPublisherContract(
            key="integration_outcome_publisher",
            version="v1",
            owner_surface=INTEGRATIONS_SURFACE,
            claim_types=INTEGRATION_CLAIM_TYPES,
            authority_keys=("integration_outcome_policy",),
            invalidation_version="v1",
        ),
    ),
    observers=(
        OutcomeObserverContract(
            key="integration_sync_outcome",
            version="v1",
            owner_surface=INTEGRATIONS_SURFACE,
            authoritative_ledger="data_movement_event",
        ),
    ),
)

RESEARCH_KNOWLEDGE_CONTRIBUTION = RegistryContribution(
    providers=(
        EvidenceProviderContract(
            key="research_record_evidence",
            version="v1",
            owner_surface=BRAIN_TRAINING_SURFACE,
            object_types=("company_research", "contact_research"),
            authority_identifiers=("source_record_id", "verified_domain"),
            freshness_seconds=86400,
        ),
        EvidenceProviderContract(
            key="research_outcome_evidence",
            version="v1",
            owner_surface=BRAIN_TRAINING_SURFACE,
            object_types=("research_stage_result",),
            authority_identifiers=("stage_result_id", "run_id"),
            freshness_seconds=31_536_000,
        ),
    ),
    claim_types=tuple(
        ClaimTypeContract(
            key=claim_type,
            version="v1",
            risk_class=risk_class,
            owner_surface=BRAIN_TRAINING_SURFACE,
        )
        for claim_type, risk_class in (
            ("research_context_fact", "low"),
            ("research_stage_outcome", "low"),
            ("research_eligibility_verdict", "high"),
        )
    ),
    authorities=(
        AcceptanceAuthorityContract(
            key="research_context_policy",
            version="v1",
            authority_type="deterministic_policy",
            owner_surface=BRAIN_TRAINING_SURFACE,
            claim_types=("research_context_fact",),
        ),
        AcceptanceAuthorityContract(
            key="research_eligibility_authority",
            version="v1",
            authority_type="domain_module",
            owner_surface=BRAIN_TRAINING_SURFACE,
            claim_types=("research_eligibility_verdict",),
        ),
        AcceptanceAuthorityContract(
            key="research_outcome_policy",
            version="v1",
            authority_type="deterministic_policy",
            owner_surface=BRAIN_TRAINING_SURFACE,
            claim_types=("research_stage_outcome",),
        ),
    ),
    publishers=(
        AcceptedPublisherContract(
            key="research_accepted_publisher",
            version="v1",
            owner_surface=BRAIN_TRAINING_SURFACE,
            claim_types=RESEARCH_CLAIM_TYPES,
            authority_keys=(
                "research_context_policy",
                "research_eligibility_authority",
                "research_outcome_policy",
            ),
            invalidation_version="v1",
        ),
    ),
    observers=(
        OutcomeObserverContract(
            key="research_run_outcome",
            version="v1",
            owner_surface=BRAIN_TRAINING_SURFACE,
            authoritative_ledger="research_run",
        ),
    ),
)

#: Every contribution this boundary registers, keyed by the surface that owns it.
#: A new client surface adds a contribution here only if it owns a NEW kind of
#: evidence; otherwise it declares a binding against an existing provider.
CONTRIBUTIONS_BY_SURFACE: dict[str, RegistryContribution] = {
    BRAIN_TRAINING_SURFACE: RegistryContribution(
        providers=(
            *INTERACTION_KNOWLEDGE_CONTRIBUTION.providers,
            *RESEARCH_KNOWLEDGE_CONTRIBUTION.providers,
        ),
        claim_types=(
            *INTERACTION_KNOWLEDGE_CONTRIBUTION.claim_types,
            *RESEARCH_KNOWLEDGE_CONTRIBUTION.claim_types,
        ),
        authorities=(
            *INTERACTION_KNOWLEDGE_CONTRIBUTION.authorities,
            *RESEARCH_KNOWLEDGE_CONTRIBUTION.authorities,
        ),
        publishers=(
            *INTERACTION_KNOWLEDGE_CONTRIBUTION.publishers,
            *RESEARCH_KNOWLEDGE_CONTRIBUTION.publishers,
        ),
        observers=RESEARCH_KNOWLEDGE_CONTRIBUTION.observers,
    ),
    INTEGRATIONS_SURFACE: INTEGRATION_KNOWLEDGE_CONTRIBUTION,
}

#: The single merged contribution: one registration call, one atomic rollback if
#: any part of it conflicts with what another app already registered.
KNOWLEDGE_INPUTS_CONTRIBUTION = RegistryContribution(
    providers=tuple(
        contract
        for contribution in CONTRIBUTIONS_BY_SURFACE.values()
        for contract in contribution.providers
    ),
    claim_types=tuple(
        contract
        for contribution in CONTRIBUTIONS_BY_SURFACE.values()
        for contract in contribution.claim_types
    ),
    authorities=tuple(
        contract
        for contribution in CONTRIBUTIONS_BY_SURFACE.values()
        for contract in contribution.authorities
    ),
    publishers=tuple(
        contract
        for contribution in CONTRIBUTIONS_BY_SURFACE.values()
        for contract in contribution.publishers
    ),
    observers=tuple(
        contract
        for contribution in CONTRIBUTIONS_BY_SURFACE.values()
        for contract in contribution.observers
    ),
)

def _owner_of(registry: OrganizationKnowledgeRegistry, kind: str, key: str) -> str:
    collection = getattr(registry, kind)
    contract = collection.get(key)
    return contract.owner_surface if contract is not None else ""


def cross_check(registry: OrganizationKnowledgeRegistry = knowledge_registry) -> None:
    """Refuse a registry in which these keys are claimed by two different surfaces.

    ``OrganizationKnowledgeRegistry.register`` already refuses an INCOMPATIBLE
    duplicate. It deliberately permits an identical re-registration, which is
    what makes startup idempotent. That leaves one gap this check closes: two
    surfaces declaring the SAME contract is agreement, but two surfaces each
    declaring a DIFFERENT contract under one key would be caught only by the
    payload comparison, and the error would name a key rather than the pair of
    surfaces that disagree. Here the disagreement is named.

    It also refuses the inverse: a contract this boundary contributed that a
    later app re-owned under different configuration is a routing change, not a
    duplicate, and every organization's version pins are keyed by ``owner_surface``.
    """

    # ``(collection attribute, human label)``, labelled explicitly: deriving one
    # from the other produced "authoritie" for a plural that does not drop an "s",
    # inside the very message a person reads when two surfaces disagree.
    collections = (
        ("providers", "evidence provider"),
        ("claim_types", "claim type"),
        ("authorities", "acceptance authority"),
        ("publishers", "publisher"),
        ("observers", "outcome observer"),
    )
    owners: dict[tuple[str, str], str] = {}
    for surface, contribution in CONTRIBUTIONS_BY_SURFACE.items():
        for kind, label in collections:
            for contract in getattr(contribution, kind):
                identity = (kind, contract.key)
                previous = owners.get(identity)
                if previous is not None and previous != surface:
                    raise KnowledgeRegistryConflict(
                        f"{label} '{contract.key}' is declared by both "
                        f"'{previous}' and '{surface}'"
                    )
                owners[identity] = surface
                registered_owner = _owner_of(registry, kind, contract.key)
                if registered_owner and registered_owner != contract.owner_surface:
                    raise KnowledgeRegistryConflict(
                        f"{label} '{contract.key}' is registered under owner surface "
                        f"'{registered_owner}', not '{contract.owner_surface}'"
                    )


def register_knowledge_input_contributions(
    registry: OrganizationKnowledgeRegistry = knowledge_registry,
) -> RegistryContribution:
    """Register every generic contribution into ``registry``, idempotently.

    ``AppConfig.ready`` runs once per process, but a test, a management command or a
    parent integration may call this again, and an identical re-registration is
    agreement rather than a conflict -- that decision belongs to
    ``OrganizationKnowledgeRegistry.register``, which compares contracts and refuses
    only incompatible ones.

    THIS DELIBERATELY KEEPS NO "ALREADY DONE" SET OF ITS OWN. A module-level set
    keyed by ``id(registry)`` was written first and was wrong: CPython reuses an
    object's id after collection, so a freshly built registry could inherit a dead
    one's registration and be left EMPTY while this function reported success. The
    registry is the only authority on what it holds.
    """

    registry.register(KNOWLEDGE_INPUTS_CONTRIBUTION)
    cross_check(registry)
    return KNOWLEDGE_INPUTS_CONTRIBUTION


def registered_provider_keys(
    registry: OrganizationKnowledgeRegistry = knowledge_registry,
) -> tuple[str, ...]:
    """Provider keys this boundary contributes, sorted, for binding validation."""

    return tuple(sorted(contract.key for contract in KNOWLEDGE_INPUTS_CONTRIBUTION.providers))


__all__ = [
    "BRAIN_TRAINING_SURFACE",
    "CONTRIBUTIONS_BY_SURFACE",
    "INTEGRATIONS_SURFACE",
    "INTEGRATION_CLAIM_TYPES",
    "INTEGRATION_KNOWLEDGE_CONTRIBUTION",
    "INTERACTION_CLAIM_TYPES",
    "INTERACTION_KNOWLEDGE_CONTRIBUTION",
    "KNOWLEDGE_INPUTS_CONTRIBUTION",
    "RESEARCH_CLAIM_TYPES",
    "RESEARCH_KNOWLEDGE_CONTRIBUTION",
    "cross_check",
    "register_knowledge_input_contributions",
    "registered_provider_keys",
]
