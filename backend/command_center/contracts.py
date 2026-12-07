"""Typed contracts for Command Center modules, engines, and platform services."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Mapping, Tuple


@dataclass(frozen=True)
class CapabilityContract:
    """A capability exposed by a module for engines or UI surfaces."""

    key: str
    description: str
    actions: Tuple[str, ...] = ()
    entitlement_key: str = ""
    audit_event_type: str = ""
    permission_key_template: str = "{module_key}.{capability_key}.{action}"
    capacity_key: str = ""
    capacity_operations: Tuple[str, ...] = ()
    capacity_exempt_operations: Tuple[str, ...] = ()
    capacity_not_applicable_reason: str = ""
    quota_meter_key: str = ""
    access_audit_event_type: str = "capability_access"
    allowed_roles: Tuple[str, ...] = ()
    engine_required_actions: Tuple[str, ...] = ()
    read_models: Tuple[str, ...] = ()
    write_models: Tuple[str, ...] = ()
    api_routes: Tuple[str, ...] = ()
    safety_notes: Tuple[str, ...] = ()
    action_input_schemas: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    action_result_schemas: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    action_error_schemas: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    action_versions: Mapping[str, int] = field(default_factory=dict)
    action_metadata: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class ModuleContract:
    """A durable domain owner with explicit data and capability boundaries."""

    key: str
    label: str
    owner: str
    status: str
    description: str
    backend_apps: Tuple[str, ...] = ()
    frontend_routes: Tuple[str, ...] = ()
    owned_models: Tuple[str, ...] = ()
    exposed_capabilities: Tuple[CapabilityContract, ...] = ()
    depends_on: Tuple[str, ...] = ()
    migration_notes: Tuple[str, ...] = ()

    def capability_keys(self) -> Tuple[str, ...]:
        return tuple(capability.key for capability in self.exposed_capabilities)


@dataclass(frozen=True)
class EngineContract:
    """An outcome orchestrator that coordinates modules, agents, and policies."""

    key: str
    label: str
    status: str
    outcome: str
    description: str
    module_dependencies: Tuple[str, ...]
    agent_surfaces: Tuple[str, ...] = ()
    policy_dependencies: Tuple[str, ...] = ()
    platform_services: Tuple[str, ...] = ()
    feature_flag_requirements: Tuple[Mapping[str, Any], ...] = ()
    capacity_requirements: Tuple[Mapping[str, Any], ...] = ()
    entry_routes: Tuple[str, ...] = ()
    audit_events: Tuple[str, ...] = ()
    migration_notes: Tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentContract:
    """A bounded worker surface that performs work for engines through DeepAgents."""

    key: str
    label: str
    status: str
    runtime_key: str
    description: str
    owning_module: str
    used_by_engines: Tuple[str, ...]
    required_context: Tuple[str, ...]
    allowed_tools: Tuple[str, ...] = ()
    required_controls: Tuple[str, ...] = ()
    audit_events: Tuple[str, ...] = ()
    production_gaps: Tuple[str, ...] = ()


@dataclass(frozen=True)
class PolicyContract:
    """A configurable tenant/client rule that governs engine behavior."""

    key: str
    label: str
    status: str
    category: str
    description: str
    governed_engines: Tuple[str, ...]
    configured_by_module: str
    decision_values: Tuple[str, ...]
    required_inputs: Tuple[str, ...] = ()
    emitted_events: Tuple[str, ...] = ()
    production_gaps: Tuple[str, ...] = ()


@dataclass(frozen=True)
class IntegrationContract:
    """A provider boundary with explicit read/write modes and audit expectations."""

    key: str
    label: str
    status: str
    provider: str
    owning_module: str
    used_by_engines: Tuple[str, ...]
    read_capabilities: Tuple[str, ...] = ()
    write_capabilities: Tuple[str, ...] = ()
    safety_modes: Tuple[str, ...] = ()
    audit_events: Tuple[str, ...] = ()
    required_field_mappings: Tuple[Mapping[str, Any], ...] = ()
    production_gaps: Tuple[str, ...] = ()


@dataclass(frozen=True)
class FeatureUpdateContract:
    """A repeatable feature-update lane that still starts from a contract."""

    key: str
    label: str
    status: str
    applies_to: Tuple[str, ...]
    required_artifacts: Tuple[str, ...]
    required_checks: Tuple[str, ...]
    review_gates: Tuple[str, ...]


@dataclass(frozen=True)
class EngineRuntimeContract:
    """The durable execution contract every engine must satisfy."""

    key: str
    label: str
    status: str
    engine_key: str
    run_identity_fields: Tuple[str, ...]
    required_state_fields: Tuple[str, ...]
    required_step_fields: Tuple[str, ...]
    required_event_types: Tuple[str, ...]
    required_audit_links: Tuple[str, ...]
    value_attribution_fields: Tuple[str, ...] = ()
    production_gaps: Tuple[str, ...] = ()


@dataclass(frozen=True)
class PlatformServiceInterfaceContract:
    """A versioned provider/consumer boundary for a shared platform service."""

    key: str
    version: str
    provider_surface: str
    operations: Tuple[str, ...]
    request_schema: str
    result_schema: str
    description: str = ""
    consumer_surfaces: Tuple[str, ...] = ()
    read_operations: Tuple[str, ...] = ()
    model_visible_operations: Tuple[str, ...] = ()
    required_controls: Tuple[str, ...] = ()


@dataclass(frozen=True)
class PlatformServiceContract:
    """A shared governing service used by modules and engines."""

    key: str
    label: str
    status: str
    responsibility: str
    contract_version: str = "legacy_unversioned"
    backend_paths: Tuple[str, ...] = ()
    frontend_paths: Tuple[str, ...] = ()
    contract_paths: Tuple[str, ...] = ()
    interfaces: Tuple[PlatformServiceInterfaceContract, ...] = ()
    owned_state: Tuple[str, ...] = ()
    required_controls: Tuple[str, ...] = ()
    forbidden_dependencies: Tuple[str, ...] = ()
    required_evidence: Tuple[str, ...] = ()
    production_gaps: Tuple[str, ...] = ()
    required_by: Tuple[str, ...] = ()
    notes: Tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentRuntimeContract:
    """The platform-level contract for agent execution."""

    key: str
    label: str
    harness: str
    status: str
    runtime_paths: Tuple[str, ...]
    required_context: Tuple[str, ...]
    required_controls: Tuple[str, ...]
    production_gaps: Tuple[str, ...] = ()


@dataclass(frozen=True)
class CommandCenterArchitecture:
    modules: Mapping[str, ModuleContract] = field(default_factory=dict)
    engines: Mapping[str, EngineContract] = field(default_factory=dict)
    agents: Mapping[str, AgentContract] = field(default_factory=dict)
    policies: Mapping[str, PolicyContract] = field(default_factory=dict)
    integrations: Mapping[str, IntegrationContract] = field(default_factory=dict)
    feature_updates: Mapping[str, FeatureUpdateContract] = field(default_factory=dict)
    engine_runtimes: Mapping[str, EngineRuntimeContract] = field(default_factory=dict)
    platform_services: Mapping[str, PlatformServiceContract] = field(
        default_factory=dict
    )
    agent_runtime: AgentRuntimeContract | None = None

    def validate(self) -> Tuple[str, ...]:
        problems = []
        for key, module in self.modules.items():
            if key != module.key:
                problems.append(f"module registry key mismatch: {key} != {module.key}")
            if not module.owned_models and module.status not in {"planned", "concept"}:
                problems.append(f"module {key} has no owned models")
            capability_keys = module.capability_keys()
            if len(capability_keys) != len(set(capability_keys)):
                problems.append(f"module {key} has duplicate capability keys")
            for capability in module.exposed_capabilities:
                if not capability.key:
                    problems.append(f"module {key} has an empty capability key")
                if not capability.actions and module.status not in {
                    "planned",
                    "concept",
                }:
                    problems.append(
                        f"module {key} capability {capability.key} must declare actions"
                    )
                if capability.actions:
                    label = f"module {key} capability {capability.key}"
                    declared_actions = set(capability.actions)
                    for field_name in (
                        "action_input_schemas",
                        "action_result_schemas",
                        "action_error_schemas",
                        "action_versions",
                        "action_metadata",
                    ):
                        unknown = set(getattr(capability, field_name)) - declared_actions
                        if unknown:
                            problems.append(
                                f"{label} {field_name} references undeclared actions: "
                                + ", ".join(sorted(unknown))
                            )
                    for action_name, version in capability.action_versions.items():
                        if (
                            isinstance(version, bool)
                            or not isinstance(version, int)
                            or version < 1
                        ):
                            problems.append(
                                f"{label} action_versions.{action_name} must be a positive integer"
                            )
                    unknown_engine_actions = set(
                        capability.engine_required_actions
                    ) - set(capability.actions)
                    if unknown_engine_actions:
                        problems.append(
                            f"{label} engine_required_actions must be declared actions: "
                            + ", ".join(sorted(unknown_engine_actions))
                        )
                    if not capability.entitlement_key:
                        problems.append(f"{label} actions must declare entitlement_key")
                    if not capability.audit_event_type:
                        problems.append(
                            f"{label} actions must declare audit_event_type"
                        )
                    if any(
                        action in {"write", "apply"} for action in capability.actions
                    ):
                        has_capacity_enforcement = bool(
                            capability.capacity_key or capability.quota_meter_key
                        )
                        if (
                            not has_capacity_enforcement
                            and not capability.capacity_not_applicable_reason
                        ):
                            problems.append(
                                f"{label} mutating actions must declare capacity_key, quota_meter_key, or capacity_not_applicable_reason"
                            )
        for key, engine in self.engines.items():
            if key != engine.key:
                problems.append(f"engine registry key mismatch: {key} != {engine.key}")
            if not engine.feature_flag_requirements:
                problems.append(f"engine {key} must declare feature flag requirements")
            for module_key in engine.module_dependencies:
                if module_key not in self.modules:
                    problems.append(
                        f"engine {key} references missing module {module_key}"
                    )
            for service_key in engine.platform_services:
                if service_key not in self.platform_services:
                    problems.append(
                        f"engine {key} references missing platform service {service_key}"
                    )
            for policy_key in engine.policy_dependencies:
                if policy_key not in self.policies:
                    problems.append(
                        f"engine {key} references missing policy {policy_key}"
                    )
            if (
                "capacity_control" in engine.platform_services
                and not engine.capacity_requirements
            ):
                problems.append(
                    f"engine {key} must declare capacity requirements when using capacity_control"
                )
            for index, requirement in enumerate(engine.feature_flag_requirements):
                label = f"engine {key} feature flag requirement {index}"
                if not isinstance(requirement, Mapping):
                    problems.append(f"{label} must be an object")
                    continue
                flag_key = str(requirement.get("flag_key") or "")
                target_type = str(requirement.get("target_type") or "")
                target_key = str(requirement.get("target_key") or "")
                required_status = str(requirement.get("required_status") or "")
                default_status = str(requirement.get("default_status") or "")
                scope = str(requirement.get("scope") or "")
                if not flag_key:
                    problems.append(f"{label} must define flag_key")
                if target_type not in {
                    "global",
                    "module",
                    "engine",
                    "surface",
                    "agent",
                }:
                    problems.append(f"{label} must define a valid target_type")
                if target_type == "engine" and target_key != key:
                    problems.append(f"{label} target_key must match engine {key}")
                if target_type != "global" and not target_key:
                    problems.append(f"{label} must define target_key")
                if required_status != "enabled":
                    problems.append(f"{label} must require enabled status")
                if default_status and default_status not in {
                    "enabled",
                    "disabled",
                    "draft",
                }:
                    problems.append(f"{label} must define a valid default_status")
                if scope not in {"organization", "user", "organization_or_user"}:
                    problems.append(f"{label} must define org/user scope")
            for index, requirement in enumerate(engine.capacity_requirements):
                label = f"engine {key} capacity requirement {index}"
                if not isinstance(requirement, Mapping):
                    problems.append(f"{label} must be an object")
                    continue
                if not requirement.get("budget_key"):
                    problems.append(f"{label} must define budget_key")
                if requirement.get("scope") != "organization_engine":
                    problems.append(f"{label} must use organization_engine scope")
                for list_key in (
                    "dimensions",
                    "governs",
                    "allocation_scope",
                    "evidence_requirements",
                ):
                    if not requirement.get(list_key):
                        problems.append(f"{label} must define {list_key}")
                evidence_requirements = tuple(
                    requirement.get("evidence_requirements") or ()
                )
                for evidence_key in (
                    "active_budget_row",
                    "policy_decision",
                    "engine_run_lineage",
                ):
                    if evidence_key not in evidence_requirements:
                        problems.append(f"{label} must require {evidence_key}")
        for key, agent in self.agents.items():
            if key != agent.key:
                problems.append(f"agent registry key mismatch: {key} != {agent.key}")
            if agent.owning_module not in self.modules:
                problems.append(
                    f"agent {key} references missing owning module {agent.owning_module}"
                )
            for engine_key in agent.used_by_engines:
                if engine_key not in self.engines:
                    problems.append(
                        f"agent {key} references missing engine {engine_key}"
                    )
                elif (
                    agent.owning_module
                    not in self.engines[engine_key].module_dependencies
                ):
                    problems.append(
                        f"agent {key} owning module {agent.owning_module} is not declared by engine {engine_key}"
                    )
            if agent.runtime_key != "deepagents_runtime":
                problems.append(f"agent {key} must use deepagents_runtime")
            for required in ("organization_id", "agent_key"):
                if required not in agent.required_context:
                    problems.append(f"agent {key} must require {required} context")
        for key, policy in self.policies.items():
            if key != policy.key:
                problems.append(f"policy registry key mismatch: {key} != {policy.key}")
            if policy.configured_by_module not in self.modules:
                problems.append(
                    f"policy {key} references missing module {policy.configured_by_module}"
                )
            for engine_key in policy.governed_engines:
                if engine_key not in self.engines:
                    problems.append(
                        f"policy {key} references missing engine {engine_key}"
                    )
                elif key not in self.engines[engine_key].policy_dependencies:
                    problems.append(
                        f"policy {key} is not declared by governed engine {engine_key}"
                    )
            if not policy.decision_values:
                problems.append(f"policy {key} must define decision values")
        for key, integration in self.integrations.items():
            if key != integration.key:
                problems.append(
                    f"integration registry key mismatch: {key} != {integration.key}"
                )
            if integration.owning_module not in self.modules:
                problems.append(
                    f"integration {key} references missing module {integration.owning_module}"
                )
            for engine_key in integration.used_by_engines:
                if engine_key not in self.engines:
                    problems.append(
                        f"integration {key} references missing engine {engine_key}"
                    )
                elif (
                    integration.owning_module
                    not in self.engines[engine_key].module_dependencies
                ):
                    problems.append(
                        f"integration {key} owning module {integration.owning_module} is not declared by engine {engine_key}"
                    )
            if (
                "dry_run" not in integration.safety_modes
                and "read_only" not in integration.safety_modes
            ):
                problems.append(f"integration {key} must expose a non-live safety mode")
            if not integration.used_by_engines:
                problems.append(f"integration {key} must declare used_by_engines")
            if integration.write_capabilities:
                if not any(
                    mode in integration.safety_modes
                    for mode in ("dry_run", "read_only")
                ):
                    problems.append(
                        f"integration {key} write capabilities must include dry_run or read_only safety"
                    )
                for lifecycle_token in ("planned", "blocked", "completed"):
                    if not any(
                        lifecycle_token in event for event in integration.audit_events
                    ):
                        problems.append(
                            f"integration {key} write capabilities must audit {lifecycle_token}"
                        )
            if integration.read_capabilities and not any(
                "read" in event for event in integration.audit_events
            ):
                problems.append(f"integration {key} read capabilities must audit reads")

            required_mapping_engines = {
                str(requirement.get("engine_key") or "")
                for requirement in integration.required_field_mappings
                if isinstance(requirement, Mapping)
            }
            for engine_key in integration.used_by_engines:
                if engine_key not in required_mapping_engines:
                    problems.append(
                        f"integration {key} must declare field mappings for engine {engine_key}"
                    )
            for index, requirement in enumerate(integration.required_field_mappings):
                label = f"integration {key} field mapping requirement {index}"
                if not isinstance(requirement, Mapping):
                    problems.append(f"{label} must be an object")
                    continue
                requirement_engine = str(requirement.get("engine_key") or "")
                if requirement_engine not in integration.used_by_engines:
                    problems.append(
                        f"{label} references undeclared engine {requirement_engine}"
                    )
                for required_key in (
                    "object_type",
                    "mapping_key",
                    "canonical_field",
                    "provider_field",
                    "direction",
                ):
                    if not requirement.get(required_key):
                        problems.append(f"{label} must define {required_key}")
                if requirement.get("direction") not in {
                    "inbound",
                    "outbound",
                    "bidirectional",
                }:
                    problems.append(f"{label} must define a valid direction")
                if not isinstance(requirement.get("required"), bool):
                    problems.append(f"{label} must define required as a boolean")
        for key, service in self.platform_services.items():
            if key != service.key:
                problems.append(
                    f"platform service registry key mismatch: {key} != {service.key}"
                )
            if (
                not service.backend_paths
                and not service.frontend_paths
                and not service.contract_paths
            ):
                problems.append(
                    f"platform service {key} must declare backend_paths, frontend_paths, or contract_paths"
                )
            for backend_path in service.backend_paths:
                if not backend_path.startswith("backend/"):
                    problems.append(
                        f"platform service {key} backend path must start with backend/: {backend_path}"
                    )
            for frontend_path in service.frontend_paths:
                if not frontend_path.startswith("frontend/"):
                    problems.append(
                        f"platform service {key} frontend path must start with frontend/: {frontend_path}"
                    )
            for contract_path in service.contract_paths:
                if not contract_path.startswith("docs/"):
                    problems.append(
                        f"platform service {key} contract path must start with docs/: {contract_path}"
                    )
            if service.contract_version != "legacy_unversioned":
                if not service.interfaces:
                    problems.append(
                        f"platform service {key} must declare versioned interfaces"
                    )
                for field_name in (
                    "owned_state",
                    "required_controls",
                    "forbidden_dependencies",
                    "required_evidence",
                ):
                    if not getattr(service, field_name):
                        problems.append(
                            f"platform service {key} must declare {field_name}"
                        )
                interface_keys = [interface.key for interface in service.interfaces]
                if len(interface_keys) != len(set(interface_keys)):
                    problems.append(
                        f"platform service {key} has duplicate interface keys"
                    )
                for interface in service.interfaces:
                    label = f"platform service {key} interface {interface.key}"
                    if not interface.version:
                        problems.append(f"{label} must define version")
                    if not interface.provider_surface:
                        problems.append(f"{label} must define provider_surface")
                    if not interface.operations:
                        problems.append(f"{label} must define operations")
                    if not interface.request_schema or not interface.result_schema:
                        problems.append(
                            f"{label} must define request and result schemas"
                        )
                    if not interface.consumer_surfaces:
                        problems.append(f"{label} must define consumer_surfaces")
                    if not interface.required_controls:
                        problems.append(f"{label} must define required_controls")
                    unknown_reads = set(interface.read_operations) - set(
                        interface.operations
                    )
                    if unknown_reads:
                        problems.append(
                            f"{label} read_operations reference unknown operations: "
                            + ", ".join(sorted(unknown_reads))
                        )
                    unknown_model_operations = set(
                        interface.model_visible_operations
                    ) - set(interface.operations)
                    if unknown_model_operations:
                        problems.append(
                            f"{label} model_visible_operations reference unknown operations: "
                            + ", ".join(sorted(unknown_model_operations))
                        )
                    non_read_model_operations = set(
                        interface.model_visible_operations
                    ) - set(interface.read_operations)
                    if non_read_model_operations:
                        problems.append(
                            f"{label} exposes non-read operations to models: "
                            + ", ".join(sorted(non_read_model_operations))
                        )
            for engine_key in service.required_by:
                if engine_key not in self.engines:
                    problems.append(
                        f"platform service {key} references missing engine {engine_key}"
                    )
                elif key not in self.engines[engine_key].platform_services:
                    problems.append(
                        f"platform service {key} is not declared by required engine {engine_key}"
                    )
        for key, feature_update in self.feature_updates.items():
            if key != feature_update.key:
                problems.append(
                    f"feature update registry key mismatch: {key} != {feature_update.key}"
                )
            for artifact in (
                "prd",
                "technical_spec",
                "task_packet",
                "test_plan",
                "review_prompt",
                "implementation_manifest",
            ):
                if artifact not in feature_update.required_artifacts:
                    problems.append(f"feature update {key} must require {artifact}")
        runtime_engine_keys = {
            runtime.engine_key for runtime in self.engine_runtimes.values()
        }
        for engine_key in self.engines:
            if engine_key not in runtime_engine_keys:
                problems.append(
                    f"engine {engine_key} must declare an engine runtime contract"
                )
        for key, runtime in self.engine_runtimes.items():
            if key != runtime.key:
                problems.append(
                    f"engine runtime registry key mismatch: {key} != {runtime.key}"
                )
            if runtime.engine_key not in self.engines:
                problems.append(
                    f"engine runtime {key} references missing engine {runtime.engine_key}"
                )
            if "organization_id" not in runtime.run_identity_fields:
                problems.append(
                    f"engine runtime {key} must include organization_id identity"
                )
            if "status" not in runtime.required_state_fields:
                problems.append(f"engine runtime {key} must include status state")
            if not runtime.required_event_types:
                problems.append(
                    f"engine runtime {key} must define required event types"
                )
            if not runtime.required_audit_links:
                problems.append(
                    f"engine runtime {key} must define required audit links"
                )
            if not runtime.value_attribution_fields:
                problems.append(
                    f"engine runtime {key} must define value attribution fields"
                )
        return tuple(problems)

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "modules": {key: asdict(value) for key, value in self.modules.items()},
            "engines": {key: asdict(value) for key, value in self.engines.items()},
            "agents": {key: asdict(value) for key, value in self.agents.items()},
            "policies": {key: asdict(value) for key, value in self.policies.items()},
            "integrations": {
                key: asdict(value) for key, value in self.integrations.items()
            },
            "feature_updates": {
                key: asdict(value) for key, value in self.feature_updates.items()
            },
            "engine_runtimes": {
                key: asdict(value) for key, value in self.engine_runtimes.items()
            },
            "platform_services": {
                key: asdict(value) for key, value in self.platform_services.items()
            },
        }
        if self.agent_runtime is not None:
            payload["agent_runtime"] = asdict(self.agent_runtime)
        return payload
