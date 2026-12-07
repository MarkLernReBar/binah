"""Current Command Center architecture registry, for this product.
The registry is the ONE catalog of modules, platform-service interfaces, engines
and policies that the capability door and the platform-service gateway validate
against. It is declarative: every entry below names code that exists in this tree,
and an entry for a surface this product does not ship is a lie a capability request
would eventually act on -- so the source registry's declarations for the CRM,
sequence and research surfaces are absent here rather than inert.
"""
from __future__ import annotations

from typing import Dict, Tuple

from .contracts import (
    AgentContract,
    CapabilityContract,
    CommandCenterArchitecture,
    EngineContract,
    EngineRuntimeContract,
    FeatureUpdateContract,
    IntegrationContract,
    ModuleContract,
    PlatformServiceContract,
    PlatformServiceInterfaceContract,
    PolicyContract,
)
from .engine_manifest import build_engine_contracts, load_engine_manifest
from .module_manifest import build_module_contracts, load_module_manifests

MODULE_MANIFESTS = load_module_manifests()
_MANIFEST_MODULES = build_module_contracts(MODULE_MANIFESTS)
ENGINE_MANIFEST = load_engine_manifest()
_manifest_engines = build_engine_contracts(ENGINE_MANIFEST)

def module_navigation(module_key: str):
    """Return the canonical immutable navigation declaration for a module."""

    return MODULE_MANIFESTS[module_key].navigation


MODULES: Dict[str, ModuleContract] = {
    "command_center_control_plane": ModuleContract(
        key="command_center_control_plane",
        label="Command Center Control Plane",
        owner="backend/command_center",
        status="implemented_v1",
        description=(
            "Owns tenant policy decisions, bounded pilot mandates, episodic "
            "approvals, and capability receipt lineage."
        ),
        backend_apps=("command_center",),
        frontend_routes=(),
        owned_models=(
            "command_center.PilotMandate",
            "command_center.PilotMandateVersion",
            "command_center.PilotMandateBudgetReservation",
            "command_center.ApprovalEpisode",
            "command_center.PolicyDecision",
            "command_center.CapabilityInvocationReceipt",
            "command_center.IntegrationMappingBundleRevision",
            "command_center.IntegrationMappingBundleMembership",
            "command_center.IntegrationMappingBundleActivation",
        ),
        exposed_capabilities=(
            CapabilityContract(
                key="pilot_mandate_governance",
                description="Create, inspect, version, stop, and revoke bounded pilot mandates.",
                actions=("read", "write"),
                entitlement_key="approval_queue",
                audit_event_type="capability.pilot_mandate_governance",
                access_audit_event_type="capability_access",
                capacity_not_applicable_reason=(
                    "Mandate governance changes local authority records; each governed "
                    "effect enforces its own atomic mandate budget at the capability door."
                ),
                read_models=(
                    "command_center.PilotMandate",
                    "command_center.PilotMandateVersion",
                    "command_center.PilotMandateBudgetReservation",
                ),
                write_models=(
                    "command_center.PilotMandate",
                    "command_center.PilotMandateVersion",
                    "command_center.PilotMandateBudgetReservation",
                ),
                api_routes=("/api/v1/command-center/policy-control/pilot-mandates/",),
            ),
            CapabilityContract(
                key="episodic_approval",
                description=(
                    "Inspect and resolve terminal D20 approval proposals through "
                    "new correlated execution episodes."
                ),
                actions=("read", "write"),
                entitlement_key="approval_queue",
                audit_event_type="capability.episodic_approval",
                access_audit_event_type="capability_access",
                # D20 is a proposer-approves rule, not a role rule. Every org
                # member reaches the door only so the policy can admit them to
                # their OWN episode; the read handler filters
                # ``principal_subject`` and ``resolve_approval_episode`` refuses
                # any decision whose proposer is not the authenticated actor.
                # Admitting no member roles here made a non-admin unable to
                # approve the edit it proposed (capability_rbac_denied), which
                # contradicts agentic_policy's proposer rule. Do NOT widen this
                # into an approver role table: the proposer rule lives once, in
                # ``agentic_policy.resolve_approval_episode``.
                allowed_roles=("user", "viewer", "operator", "admin", "superadmin"),
                capacity_not_applicable_reason=(
                    "Approval decisions resolve one existing proposal and remain "
                    "idempotent; the approved effect enforces its own capability policy."
                ),
                read_models=("command_center.ApprovalEpisode",),
                write_models=(
                    "command_center.ApprovalEpisode",
                    "command_center.EngineRun",
                ),
                api_routes=("/api/v1/command-center/policy-control/approval-requests/",),
                safety_notes=(
                    "Admission is org-member-wide by design so a member can resolve "
                    "the episode they proposed; the proposer rule and tenant scope "
                    "are enforced in agentic_policy.resolve_approval_episode "
                    "(principal_subject must equal the acting principal) and in "
                    "EpisodicApprovalReadHandler's principal filter. No member can "
                    "inspect or decide another member's proposal, and admin/superadmin "
                    "retain the existing capability fallback.",
                ),
            ),
        ),
    ),
    "organization_knowledge": ModuleContract(
        key="organization_knowledge",
        label="Organization Knowledge",
        owner="backend/organization_knowledge",
        status="implemented_v1",
        description=(
            "Owns accepted organization context and its governed human-review "
            "maintenance decisions."
        ),
        backend_apps=("organization_knowledge",),
        frontend_routes=(),
        owned_models=(
            "organization_knowledge.KnowledgeMaintenanceProposal",
            "organization_knowledge.KnowledgeMaintenanceDecision",
            "organization_knowledge.KnowledgeAccessReceipt",
            "organization_knowledge.AcceptedKnowledgeIdentityKey",
            "organization_knowledge.AcceptedKnowledgeInvalidation",
            "organization_knowledge.AcceptedKnowledgeProjection",
            "organization_knowledge.AcceptedKnowledgeRelationship",
            "organization_knowledge.AcceptedKnowledgeRetraction",
            "organization_knowledge.AcceptedKnowledgeRevision",
            "organization_knowledge.BrainBeliefEvent",
            "organization_knowledge.BrainClaim",
            "organization_knowledge.BrainCorePackException",
            "organization_knowledge.BrainFactValue",
            "organization_knowledge.BrainLink",
            "organization_knowledge.BrainPage",
            "organization_knowledge.BrainPageEdit",
            "organization_knowledge.BrainPageRevision",
            "organization_knowledge.BrainReviewDecision",
            "organization_knowledge.Brief",
            "organization_knowledge.KnowledgeAccessGrantAssignment",
            "organization_knowledge.KnowledgeAccessPolicy",
            "organization_knowledge.KnowledgeCandidate",
            "organization_knowledge.KnowledgeCandidateInput",
            "organization_knowledge.KnowledgeClaimUsageRollup",
            "organization_knowledge.KnowledgeEffectLedgerEntry",
            "organization_knowledge.KnowledgeEvidence",
            "organization_knowledge.KnowledgeGraphEdge",
            "organization_knowledge.KnowledgeGraphNode",
            "organization_knowledge.KnowledgeGraphSnapshot",
            "organization_knowledge.KnowledgeIdentityProjection",
            "organization_knowledge.KnowledgeIdentityRevision",
            "organization_knowledge.KnowledgeInvalidation",
            "organization_knowledge.KnowledgeLibraryVersion",
            "organization_knowledge.KnowledgeObject",
            "organization_knowledge.KnowledgeObjectTypeLabel",
            "organization_knowledge.KnowledgeOutcomeObservation",
            "organization_knowledge.KnowledgeRelationship",
            "organization_knowledge.KnowledgeRevision",
            "organization_knowledge.KnowledgeTombstone",
            "organization_knowledge.KnowledgeTriageAnnotation",
            "organization_knowledge.Playbook",
            "organization_knowledge.PlaybookSlot",
            "organization_knowledge.PlaybookSourceBinding",
        ),
        exposed_capabilities=(
            CapabilityContract(
                key="maintenance_decision",
                description=(
                    "Accept, dismiss, retract, or defer one current maintenance "
                    "proposal with receipt-backed effect proof."
                ),
                actions=("write",),
                entitlement_key="human_review_queue",
                audit_event_type="capability.knowledge_maintenance_decision",
                access_audit_event_type="capability_access",
                allowed_roles=("admin", "superadmin"),
                capacity_not_applicable_reason=(
                    "A maintenance decision settles one existing proposal and creates "
                    "one append-only decision receipt; accepted effects execute through "
                    "their separately governed knowledge lifecycle action."
                ),
                read_models=(
                    "organization_knowledge.KnowledgeMaintenanceProposal",
                    "organization_knowledge.AcceptedKnowledgeProjection",
                    "organization_knowledge.AcceptedKnowledgeRevision",
                    "organization_knowledge.KnowledgeAccessReceipt",
                ),
                write_models=(
                    "organization_knowledge.KnowledgeMaintenanceDecision",
                    "organization_knowledge.KnowledgeAccessReceipt",
                ),
                safety_notes=(
                    "The current human membership, access grants, proposal revision, "
                    "and supplied effect receipt are re-read under one tenant-bound lock.",
                    "System principals are not admitted; Aria reaches this local write "
                    "through the capability door's approval episode.",
                ),
            ),
            CapabilityContract(
                key="brain_note",
                description=(
                    "Save, remember or add one shared note to the Company Brain (the "
                    "shared Brain, company knowledge, a fact, rule or policy the whole "
                    "team should know). It files the note as a proposal that waits in "
                    "the review queue and is never published by this call."
                ),
                actions=("write",),
                entitlement_key="human_review_queue",
                audit_event_type="capability.knowledge_brain_note",
                access_audit_event_type="capability_access",
                allowed_roles=("member", "admin", "superadmin"),
                capacity_not_applicable_reason=(
                    "A Brain note proposal writes one pending page and claim for review; "
                    "it consumes no sending or research capacity."
                ),
                read_models=("organization_knowledge.BrainPage",),
                write_models=(
                    "organization_knowledge.BrainPage",
                    "organization_knowledge.BrainClaim",
                ),
                safety_notes=(
                    "The call only files a proposed page; acceptance stays with an "
                    "organization administrator in the Brain review queue.",
                    "Aria reaches this local write through the capability door's "
                    "approval episode.",
                ),
            ),
        ),
    ),
}
MODULES = {**MODULES, **_MANIFEST_MODULES}

PLATFORM_SERVICES: Dict[str, PlatformServiceContract] = {
    "organization_knowledge": PlatformServiceContract(
        key="organization_knowledge",
        label="Organization Knowledge",
        status="accepted_context_runtime_active",
        responsibility=(
            "Provide one organization-scoped, evidence-backed publication substrate "
            "through versioned non-activating intake, identity-resolution, accepted-publication, "
            "resolve, expand, operational-context, outcome-observation, evidence, deletion, and "
            "receipt interfaces while domain modules retain authority."
        ),
        contract_version="1.3",
        backend_paths=("backend/organization_knowledge/",),
        contract_paths=(
            "docs/architecture/components/organization-knowledge.md",
            "docs/contracts/organization-knowledge/",
        ),
        interfaces=tuple(
            PlatformServiceInterfaceContract(
                key=key,
                version=version,
                provider_surface="organization_knowledge",
                operations=operations,
                request_schema=f"organization_knowledge/schemas/{key}.v1.schema.json#/$defs/Request",
                result_schema=f"organization_knowledge/schemas/{key}.v1.schema.json#/$defs/Result",
                description=description,
                consumer_surfaces=consumers,
                read_operations=read_operations,
                model_visible_operations=model_visible_operations,
                required_controls=(
                    "organization_scope",
                    "permission_scope",
                    "provenance",
                    "version_compatibility",
                    "access_receipt",
                    *interface_controls,
                ),
            )
            for (
                key,
                version,
                operations,
                consumers,
                read_operations,
                model_visible_operations,
                description,
                interface_controls,
            ) in (
                (
                    "knowledge.publish",
                    "v1",
                    ("publish", "supersede"),
                    ("integrations_layer", "brain_training", "aria_orchestration"),
                    (),
                    (),
                    "Record provider-neutral evidence intake without activating it.",
                    ("non_activating_intake", "same_tenant_lineage"),
                ),
                (
                    "knowledge.identity-resolution",
                    "v1",
                    ("resolve_identity", "merge_identity", "split_identity"),
                    ("command_center_control_plane", "integrations_layer"),
                    ("resolve_identity",),
                    (),
                    "Resolve authority-qualified identities and govern reversible corrections.",
                    (
                        "authority_qualified_identifiers",
                        "display_name_never_sufficient",
                        "reversible_merge_split",
                        "same_tenant_lineage",
                        "review_receipt_for_ambiguity",
                    ),
                ),
                (
                    "knowledge.accepted-publication",
                    "v1",
                    ("publish_accepted", "supersede_accepted", "retract_accepted"),
                    (
                        "command_center_control_plane",
                        "brain_training",
                        "aria_orchestration",
                        "integrations_layer",
                    ),
                    (),
                    (),
                    "Publish an authority-approved projection through the sole activation door.",
                    (
                        "registered_acceptance_authority",
                        "deterministic_policy_decision",
                        "high_risk_domain_or_human_approval",
                        "same_tenant_lineage",
                        "invalidation_propagation",
                    ),
                ),
                (
                    "knowledge.resolve",
                    "v1",
                    ("resolve", "search"),
                    ("aria_orchestration", "brain_training"),
                    ("resolve", "search"),
                    ("resolve", "search"),
                    "Resolve accepted, cited organization context within explicit budgets.",
                    ("accepted_publications_only",),
                ),
                (
                    "knowledge.expand",
                    "v1",
                    ("expand",),
                    ("aria_orchestration",),
                    ("expand",),
                    ("expand",),
                    "Expand accepted relationships with per-hop authorization and bounds.",
                    ("accepted_publications_only", "same_tenant_lineage"),
                ),
                (
                    "knowledge.reflection", "v1", ("read_window", "lookup", "propose"),
                    ("organization_knowledge",), ("read_window", "lookup"), (),
                    "Read bounded accepted evidence and retain review-only reflection proposals.",
                    ("accepted_publications_only", "human_review_required", "same_tenant_lineage"),
                ),
                (
                    "knowledge.operational-context",
                    "v1",
                    ("prepare_context",),
                    (
                        "aria_orchestration",
                        "command_center_control_plane",
                        "agent_observability",
                    ),
                    ("prepare_context",),
                    ("prepare_context",),
                    "Prepare accepted context plus module-owned live-read requirements.",
                    (
                        "accepted_publications_only",
                        "module_owned_live_reads_and_aggregates",
                    ),
                ),
                (
                    "knowledge.outcome-observation",
                    "v1",
                    ("observe_outcome",),
                    (
                        "command_center_control_plane",
                        "aria_orchestration",
                        "brain_training",
                        "integrations_layer",
                    ),
                    (),
                    (),
                    "Record non-activating feedback linked to an authoritative outcome ledger.",
                    (
                        "non_activating_intake",
                        "authoritative_outcome_reference",
                        "context_receipt_lineage",
                        "idempotent_observation",
                    ),
                ),
                (
                    "knowledge.evidence",
                    "v1",
                    ("read_evidence",),
                    ("aria_orchestration", "agent_observability"),
                    ("read_evidence",),
                    ("read_evidence",),
                    "Read evidence and provenance for an accepted claim.",
                    ("same_tenant_lineage",),
                ),
                (
                    "knowledge.delete",
                    "v1",
                    ("delete", "tombstone"),
                    ("integrations_layer", "core_platform", "brain_training"),
                    (),
                    (),
                    "Tombstone source evidence and invalidate dependent projections.",
                    ("invalidation_propagation", "domain_record_untouched"),
                ),
                (
                    "knowledge.receipt",
                    "v1",
                    ("read_receipt",),
                    ("agent_observability", "core_platform"),
                    ("read_receipt",),
                    (),
                    "Read a tenant-scoped knowledge access or traversal receipt.",
                    ("same_tenant_lineage",),
                ),
            )
        ),
        owned_state=(
            "knowledge_intake_identity",
            "intake_evidence_copies_and_references",
            "published_projection_revisions",
            "cross_source_identity_projection_and_lineage",
            "cross_module_relationships_and_provenance",
            "freshness_invalidation_and_tombstone_state",
            "knowledge_access_receipts",
        ),
        required_controls=(
            "organization_and_permission_isolation",
            "non_transferable_domain_authority",
            "accepted_fact_admission",
            "registered_claim_type_risk",
            "high_risk_domain_or_human_authority",
            "fail_closed_access",
            "bounded_traversal",
            "bounded_live_read_latency_and_cost",
            "source_freshness",
            "contradiction_and_unknown_disposition",
            "deletion_propagation",
            "idempotent_ingestion",
            "authority_qualified_identity_resolution",
            "replayable_derivation_lineage",
            "non_activating_outcome_observation",
        ),
        forbidden_dependencies=(
            "client_specific_branches",
            "provider_specific_core_logic",
            "direct_cross_module_orm_reads",
            "agent_runtime_ownership",
            "operational_source_of_truth_ownership",
            "candidate_claim_activation",
            "dual_domain_fact_authority",
            "canonical_domain_identity_ownership",
            "engine_outcome_ledger_ownership",
            "generic_confidence_based_admission",
        ),
        required_evidence=(
            "provider_and_consumer_without_core_change",
            "cross_tenant_isolation",
            "permission_inheritance",
            "deletion_propagation",
            "provenance_and_citation",
            "evidence_candidate_acceptance_receipt_chain",
            "cross_cutting_admission_fail_closed",
            "candidate_excluded_from_context",
            "operational_question_receipt_chain",
            "stale_conflicting_denied_and_truncated_replay",
            "display_name_only_identity_rejection",
            "reversible_identity_merge_split_lineage",
            "deterministic_and_deep_agents_derivation_replay",
            "outcome_observation_non_activation",
            "restart_restore_and_scale",
        ),
        production_gaps=(
            "Provider-neutral storage, revisions, tombstones, receipts, strict isolation, authority-gated accepted publication, Deep Agents candidate compilation, accepted-only bounded traversal, Context Profile binding, and the generic read gateway are active through okl-03.",
            "Accepted-publication deployment migration proof remains behind the governed deployment path.",
            "Modularity, identity ambiguity and reversible correction, derivation replay, outcome causality, deletion, isolation, scale, and QTC gold-question proof land behind okl-04.",
        ),
        notes=(
            "Domain modules own original evidence, accepted facts/artifacts, and current operational truth; publication never transfers authority.",
            "Context Profiles owns selection and weighting; Aria owns agent orchestration; integrations transport normalized evidence only.",
            "Legacy knowledge stores and direct ORM consumers were removed by the pre-user OKL-07 hard cut.",
            "Identity is an organization-scoped cross-source projection only; domain modules remain canonical identity authorities.",
            "Outcome observations reference engine/module-owned ledgers and can become resolvable only through evidence, candidate, and accepted-publication governance.",
        ),
    ),
    "task_outbox": PlatformServiceContract(
        key="task_outbox",
        label="Durable Task Outbox",
        status="beat_release_and_recovery_implemented",
        responsibility=(
            "Persist tenant-scoped task rows and expose atomic enqueue, bounded "
            "release, claim, lease recovery, and telemetry primitives before adoption."
        ),
        backend_paths=("backend/task_outbox/",),
        interfaces=(
            PlatformServiceInterfaceContract(
                key="schedule_admission",
                version="v1",
                provider_surface="core_platform",
                operations=("admit_due_rows_for_tenant",),
                request_schema=(
                    "task_outbox/schemas/" "schedule-admission.v1.schema.json#/$defs/Request"
                ),
                result_schema=(
                    "task_outbox/schemas/" "schedule-admission.v1.schema.json#/$defs/Result"
                ),
                description=(
                    "Admit due rows for a tenant's registered schedule_registry / "
                    "ScheduleFamily entries through task-dispatcher's shared fan-out."
                ),
                consumer_surfaces=("aria_orchestration", "command_center_control_plane"),
                required_controls=("idempotent_admission", "tenant_scope"),
            ),
        ),
        notes=(
            "Phase 0 now includes K-bounded release, expired-lease recovery, poison-at-six dead letters, and the typed async telemetry contract.",
            "Registered beat drain and sweep tasks publish bounded released tickets and recover expired work.",
            "Real producer/consumer migration, effect-once leaves, D22 tenant binding, per-cell SQS/CloudWatch infrastructure, and governed target-runtime proof remain open.",
        ),
    ),

}

ENGINES: Dict[str, EngineContract] = {}
ENGINES = {**ENGINES, **_manifest_engines}

POLICIES: Dict[str, PolicyContract] = {}

INTEGRATIONS: Dict[str, IntegrationContract] = {}

ENGINE_RUNTIMES: Dict[str, EngineRuntimeContract] = {}

FEATURE_UPDATES: Dict[str, FeatureUpdateContract] = {
    "platform_service_update": FeatureUpdateContract(
        key="platform_service_update",
        label="Platform Service Update",
        status="active_contract_lane",
        applies_to=("platform_services",),
        required_artifacts=(
            "prd",
            "technical_spec",
            "task_packet",
            "test_plan",
            "review_prompt",
            "implementation_manifest",
        ),
        required_checks=("contract_verify", "backend_check", "targeted_tests"),
        review_gates=(
            "interface_versioning",
            "owner_boundary",
            "tenant_isolation",
            "fail_closed",
            "provenance",
            "observability",
            "extensibility",
            "migration",
        ),
    ),
    "module_update": FeatureUpdateContract(
        key="module_update",
        label="Module Update",
        status="active_contract_lane",
        applies_to=("modules",),
        required_artifacts=(
            "prd",
            "technical_spec",
            "task_packet",
            "test_plan",
            "review_prompt",
            "implementation_manifest",
        ),
        required_checks=("contract_verify", "backend_check", "targeted_tests"),
        review_gates=("data_ownership", "api_contract", "ui_route", "audit_events"),
    ),
    "engine_update": FeatureUpdateContract(
        key="engine_update",
        label="Engine Update",
        status="active_contract_lane",
        applies_to=("engines",),
        required_artifacts=(
            "prd",
            "technical_spec",
            "task_packet",
            "test_plan",
            "review_prompt",
            "implementation_manifest",
        ),
        required_checks=("contract_verify", "backend_check", "targeted_tests"),
        review_gates=(
            "module_dependencies",
            "runtime_records",
            "policy_decisions",
            "value_attribution",
        ),
    ),
    "agent_update": FeatureUpdateContract(
        key="agent_update",
        label="Agent Update",
        status="active_contract_lane",
        applies_to=("agents",),
        required_artifacts=(
            "prd",
            "technical_spec",
            "task_packet",
            "test_plan",
            "review_prompt",
            "implementation_manifest",
        ),
        required_checks=("contract_verify", "backend_check", "targeted_tests"),
        review_gates=(
            "deepagents_runtime",
            "context_pack",
            "tool_safety",
            "traceability",
        ),
    ),
    "policy_update": FeatureUpdateContract(
        key="policy_update",
        label="Policy Update",
        status="active_contract_lane",
        applies_to=("policies",),
        required_artifacts=(
            "prd",
            "technical_spec",
            "task_packet",
            "test_plan",
            "review_prompt",
            "implementation_manifest",
        ),
        required_checks=("contract_verify", "backend_check", "targeted_tests"),
        review_gates=(
            "configuration_scope",
            "decision_values",
            "fail_closed",
            "audit_events",
        ),
    ),
    "integration_update": FeatureUpdateContract(
        key="integration_update",
        label="Integration Update",
        status="active_contract_lane",
        applies_to=("integrations",),
        required_artifacts=(
            "prd",
            "technical_spec",
            "task_packet",
            "test_plan",
            "review_prompt",
            "implementation_manifest",
        ),
        required_checks=("contract_verify", "backend_check", "targeted_tests"),
        review_gates=("provider_modes", "dry_run", "data_movement_events", "readbacks"),
    ),
    "feature_update": FeatureUpdateContract(
        key="feature_update",
        label="Feature Update",
        status="active_contract_lane",
        applies_to=("modules", "engines", "agents", "policies", "integrations"),
        required_artifacts=(
            "prd",
            "technical_spec",
            "task_packet",
            "test_plan",
            "review_prompt",
            "implementation_manifest",
        ),
        required_checks=(
            "contract_verify",
            "backend_check",
            "frontend_check",
            "targeted_tests",
        ),
        review_gates=("contract_fidelity", "safety", "auditability", "extensibility"),
    ),
    "design_system_update": FeatureUpdateContract(
        key="design_system_update",
        label="Design System Update",
        status="active_contract_lane",
        applies_to=("platform_services", "frontend_shell", "modules", "engines"),
        required_artifacts=(
            "prd",
            "technical_spec",
            "task_packet",
            "test_plan",
            "review_prompt",
            "implementation_manifest",
        ),
        required_checks=(
            "contract_verify",
            "frontend_check",
            "targeted_tests",
            "accessibility_review",
        ),
        review_gates=(
            "component_reuse",
            "token_alignment",
            "responsive_layout",
            "accessibility",
            "command_center_consistency",
        ),
    ),
}


ARCHITECTURE = CommandCenterArchitecture(
    modules=MODULES,
    engines=ENGINES,
    agents={},
    policies=POLICIES,
    integrations=INTEGRATIONS,
    feature_updates=FEATURE_UPDATES,
    engine_runtimes=ENGINE_RUNTIMES,
    platform_services=PLATFORM_SERVICES,
)


def get_architecture() -> CommandCenterArchitecture:
    return ARCHITECTURE


def architecture_validation_errors() -> Tuple[str, ...]:
    return ARCHITECTURE.validate()
