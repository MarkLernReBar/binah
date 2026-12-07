"""Provider-neutral Organization Knowledge consumer profile for Quote-to-Cash."""

from __future__ import annotations

from ..operational_profiles import (
    AcceptedPublicationRouteContract,
    AggregateReadContract,
    IdentityAnchorContract,
    LiveReadContract,
    OperationalKnowledgeProfile,
)
from ..registries import (
    AcceptanceAuthorityContract,
    AcceptedPublisherContract,
    ClaimTypeContract,
    EvidenceProviderContract,
    OrganizationKnowledgeRegistry,
    OrganizationRegistryConfiguration,
    RegistryContribution,
)

QTC_KNOWLEDGE_PROVIDER_BINDINGS = {
    "hubspot_crm": "qtc_crm_record_evidence",
    "docusign_signature": "qtc_signature_record_evidence",
    "management_portal": "qtc_provisioning_record_evidence",
    "paysimple_billing": "qtc_billing_record_evidence",
    "rillet_erp": "qtc_ledger_record_evidence",
    "snowflake_reconciliation": "qtc_reconciliation_record_evidence",
}

QTC_KNOWLEDGE_CONTRIBUTION = RegistryContribution(
    providers=(
        EvidenceProviderContract(
            "qtc_crm_record_evidence",
            "v1",
            "integrations_layer",
            ("organization", "legal_entity", "property", "order"),
            ("crm_company_id", "crm_deal_id", "crm_ticket_id"),
            900,
        ),
        EvidenceProviderContract(
            "qtc_signature_record_evidence",
            "v1",
            "integrations_layer",
            ("order",),
            ("signature_envelope_id",),
            300,
        ),
        EvidenceProviderContract(
            "qtc_provisioning_record_evidence",
            "v1",
            "integrations_layer",
            ("organization", "legal_entity", "property", "order"),
            (
                "management_org_id",
                "management_entity_id",
                "management_property_id",
                "management_order_id",
            ),
            900,
        ),
        EvidenceProviderContract(
            "qtc_billing_record_evidence",
            "v1",
            "integrations_layer",
            ("organization", "legal_entity", "invoice"),
            ("billing_customer_id", "billing_entity_id", "billing_invoice_id"),
            900,
        ),
        EvidenceProviderContract(
            "qtc_ledger_record_evidence",
            "v1",
            "integrations_layer",
            ("legal_entity", "invoice"),
            ("erp_entity_id", "erp_invoice_id", "ledger_entry_id"),
            3600,
        ),
        EvidenceProviderContract(
            "qtc_reconciliation_record_evidence",
            "v1",
            "integrations_layer",
            ("order", "invoice"),
            ("warehouse_order_id", "warehouse_invoice_id", "warehouse_record_id"),
            3600,
        ),
    ),
    claim_types=(
        ClaimTypeContract(
            "qtc_customer_identity",
            "v1",
            "high",
            "quote_to_cash_engine",
        ),
        ClaimTypeContract(
            "qtc_order_state",
            "v1",
            "high",
            "quote_to_cash_engine",
        ),
        ClaimTypeContract(
            "qtc_provisioning_state",
            "v1",
            "high",
            "quote_to_cash_engine",
        ),
        ClaimTypeContract(
            "qtc_billing_state",
            "v1",
            "high",
            "quote_to_cash_engine",
        ),
        ClaimTypeContract(
            "qtc_reconciliation_state",
            "v1",
            "high",
            "quote_to_cash_engine",
        ),
    ),
    authorities=(
        AcceptanceAuthorityContract(
            "qtc_customer_domain_authority",
            "v1",
            "domain_module",
            "quote_to_cash_engine",
            ("qtc_customer_identity",),
        ),
        AcceptanceAuthorityContract(
            "qtc_order_domain_authority",
            "v1",
            "domain_module",
            "quote_to_cash_engine",
            ("qtc_order_state",),
        ),
        AcceptanceAuthorityContract(
            "qtc_provisioning_domain_authority",
            "v1",
            "domain_module",
            "quote_to_cash_engine",
            ("qtc_provisioning_state",),
        ),
        AcceptanceAuthorityContract(
            "qtc_billing_domain_authority",
            "v1",
            "domain_module",
            "quote_to_cash_engine",
            ("qtc_billing_state",),
        ),
        AcceptanceAuthorityContract(
            "qtc_reconciliation_domain_authority",
            "v1",
            "domain_module",
            "quote_to_cash_engine",
            ("qtc_reconciliation_state",),
        ),
    ),
    publishers=(
        AcceptedPublisherContract(
            "qtc_domain_accepted_publisher",
            "v1",
            "quote_to_cash_engine",
            (
                "qtc_customer_identity",
                "qtc_order_state",
                "qtc_provisioning_state",
                "qtc_billing_state",
                "qtc_reconciliation_state",
            ),
            (
                "qtc_customer_domain_authority",
                "qtc_order_domain_authority",
                "qtc_provisioning_domain_authority",
                "qtc_billing_domain_authority",
                "qtc_reconciliation_domain_authority",
            ),
            "v1",
        ),
    ),
)

QTC_OPERATIONAL_KNOWLEDGE_PROFILE = OperationalKnowledgeProfile(
    key="qtc_revenue_operations",
    version="v1",
    identity_chain=(
        IdentityAnchorContract(
            "organization",
            "organization_id",
            (
                "crm_company_id",
                "management_org_id",
                "billing_customer_id",
            ),
        ),
        IdentityAnchorContract(
            "legal_entity",
            "legal_entity_id",
            (
                "management_entity_id",
                "billing_entity_id",
                "erp_entity_id",
            ),
            parent_key="organization",
        ),
        IdentityAnchorContract(
            "property",
            "property_id",
            ("management_property_id", "crm_company_id"),
            parent_key="legal_entity",
        ),
        IdentityAnchorContract(
            "order",
            "order_id",
            (
                "crm_deal_id",
                "signature_envelope_id",
                "management_order_id",
                "warehouse_order_id",
            ),
            parent_key="property",
        ),
        IdentityAnchorContract(
            "invoice",
            "invoice_id",
            (
                "billing_invoice_id",
                "erp_invoice_id",
                "warehouse_invoice_id",
            ),
            parent_key="order",
        ),
    ),
    publication_routes=(
        AcceptedPublicationRouteContract(
            "qtc_customer_identity_route",
            "v1",
            ("organization", "legal_entity", "property"),
            (
                "qtc_crm_record_evidence",
                "qtc_provisioning_record_evidence",
                "qtc_billing_record_evidence",
                "qtc_ledger_record_evidence",
            ),
            ("qtc_customer_identity",),
            "qtc_customer_domain_authority",
            "qtc_domain_accepted_publisher",
        ),
        AcceptedPublicationRouteContract(
            "qtc_order_state_route",
            "v1",
            ("order",),
            (
                "qtc_crm_record_evidence",
                "qtc_signature_record_evidence",
                "qtc_provisioning_record_evidence",
                "qtc_reconciliation_record_evidence",
            ),
            ("qtc_order_state",),
            "qtc_order_domain_authority",
            "qtc_domain_accepted_publisher",
        ),
        AcceptedPublicationRouteContract(
            "qtc_provisioning_state_route",
            "v1",
            ("property", "order"),
            ("qtc_provisioning_record_evidence",),
            ("qtc_provisioning_state",),
            "qtc_provisioning_domain_authority",
            "qtc_domain_accepted_publisher",
        ),
        AcceptedPublicationRouteContract(
            "qtc_billing_state_route",
            "v1",
            ("organization", "legal_entity", "invoice"),
            ("qtc_billing_record_evidence", "qtc_ledger_record_evidence"),
            ("qtc_billing_state",),
            "qtc_billing_domain_authority",
            "qtc_domain_accepted_publisher",
        ),
        AcceptedPublicationRouteContract(
            "qtc_reconciliation_state_route",
            "v1",
            ("order", "invoice"),
            (
                "qtc_crm_record_evidence",
                "qtc_billing_record_evidence",
                "qtc_ledger_record_evidence",
                "qtc_reconciliation_record_evidence",
            ),
            ("qtc_reconciliation_state",),
            "qtc_reconciliation_domain_authority",
            "qtc_domain_accepted_publisher",
        ),
    ),
    live_reads=(
        LiveReadContract(
            "qtc_order_live_read",
            "v1",
            "quotes",
            ("order",),
            ("qtc_crm_record_evidence", "qtc_signature_record_evidence"),
            "quote_order_state_read",
            300,
            "live_read_required",
            "review_required",
        ),
        LiveReadContract(
            "qtc_provisioning_live_read",
            "v1",
            "quotes",
            ("property", "order"),
            ("qtc_provisioning_record_evidence",),
            "quote_provisioning_state_read",
            900,
            "live_read_required",
            "review_required",
        ),
        LiveReadContract(
            "qtc_billing_live_read",
            "v1",
            "quotes",
            ("invoice",),
            ("qtc_billing_record_evidence", "qtc_ledger_record_evidence"),
            "quote_billing_state_read",
            900,
            "live_read_required",
            "review_required",
        ),
        LiveReadContract(
            "qtc_reconciliation_live_read",
            "v1",
            "analytics",
            ("order", "invoice"),
            (
                "qtc_ledger_record_evidence",
                "qtc_reconciliation_record_evidence",
            ),
            "qtc_reconciliation_state_read",
            3600,
            "live_read_required",
            "review_required",
        ),
    ),
    aggregate_reads=(
        AggregateReadContract(
            "qtc_order_lifecycle_population",
            "v1",
            "quotes",
            "quote_lifecycle_aggregate",
            "order",
            "matching_order_count",
            "eligible_order_count",
            "as_of",
            ("organization", "legal_entity", "property", "lifecycle_state"),
        ),
        AggregateReadContract(
            "qtc_invoice_reconciliation_population",
            "v1",
            "analytics",
            "qtc_invoice_reconciliation_aggregate",
            "invoice",
            "contradictory_invoice_count",
            "eligible_invoice_count",
            "as_of",
            ("organization", "legal_entity", "property", "reconciliation_state"),
        ),
    ),
)


def build_qtc_knowledge_registry() -> OrganizationKnowledgeRegistry:
    registry = OrganizationKnowledgeRegistry()
    registry.register(QTC_KNOWLEDGE_CONTRIBUTION)
    QTC_OPERATIONAL_KNOWLEDGE_PROFILE.validate(registry)
    return registry


def qtc_organization_registry_configuration(
    organization_id: str,
) -> OrganizationRegistryConfiguration:
    registry = build_qtc_knowledge_registry()
    enabled = (
        *registry.providers.values(),
        *registry.publishers.values(),
        *registry.authorities.values(),
    )
    return OrganizationRegistryConfiguration(
        organization_id=organization_id,
        provider_keys=tuple(registry.providers),
        publisher_keys=tuple(registry.publishers),
        authority_keys=tuple(registry.authorities),
        version_pins=tuple((contract.key, contract.version) for contract in enabled),
    )
