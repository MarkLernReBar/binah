"""Immutable, filesystem-only module declarations for Command Center."""

from __future__ import annotations

import json
from dataclasses import dataclass, fields
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from .contracts import CapabilityContract, ModuleContract

DEFAULT_MANIFEST_PATH = Path(__file__).with_name("module_manifest.json")


class ModuleManifestError(ValueError):
    """Raised when a module manifest cannot safely become a runtime contract."""


@dataclass(frozen=True)
class CapabilityManifest:
    key: str
    actions: tuple[str, ...]
    entitlement_key: str
    audit_event_type: str
    access_audit_event_type: str
    capacity_key: str
    quota_meter_key: str


@dataclass(frozen=True)
class ArchitectureCapabilityProjection:
    owning_module: str
    required_gates: tuple[str, ...]
    paths: tuple[str, ...]


@dataclass(frozen=True)
class ModuleManifest:
    generated: bool
    default_enabled: bool
    runtime_key: str
    architecture_unit: str
    surface: str
    aliases: tuple[str, ...]
    contract: ModuleContract
    capabilities: tuple[CapabilityManifest, ...]
    architecture_capabilities: Mapping[str, ArchitectureCapabilityProjection]
    handler_actions: tuple[tuple[str, str], ...]
    navigation: Mapping[str, str]
    access_policy_key: str
    roles: tuple[str, ...]
    feature_flags: tuple[str, ...]
    events: tuple[str, ...]
    usage: Mapping[str, Mapping[str, str]]
    constraints: Mapping[str, tuple[str, ...]]


def _require_mapping(value: Any, *, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ModuleManifestError(f"{label} must be an object")
    return value


def _require_string(value: Any, *, label: str, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        suffix = " a string" if allow_empty else " a non-empty string"
        raise ModuleManifestError(f"{label} must be{suffix}")
    if (not allow_empty and not value) or (value and value.strip() != value):
        suffix = "an empty or trimmed string" if allow_empty else "a trimmed non-empty string"
        raise ModuleManifestError(f"{label} must be {suffix}")
    return value


def _require_bool(value: Any, *, label: str) -> bool:
    if not isinstance(value, bool):
        raise ModuleManifestError(f"{label} must be a boolean")
    return value


def _reject_duplicate_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ModuleManifestError(f"duplicate field {key}")
        result[key] = value
    return result


def _string_tuple(value: Any, *, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ModuleManifestError(f"{label} must be an array of strings")
    return tuple(value)


def _mapping_of_strings(value: Any, *, label: str) -> Mapping[str, str]:
    raw = _require_mapping(value, label=label)
    if any(
        not isinstance(key, str) or not isinstance(item, str)
        for key, item in raw.items()
    ):
        raise ModuleManifestError(f"{label} must map strings to strings")
    return MappingProxyType(dict(raw))


def _capability_contract(raw: Any, *, label: str) -> CapabilityContract:
    payload = _require_mapping(raw, label=label)
    known = {field.name for field in fields(CapabilityContract)}
    unknown = sorted(set(payload) - known)
    if unknown:
        raise ModuleManifestError(f"{label} has unknown fields: {', '.join(unknown)}")
    for name in (
        "key",
        "description",
        "entitlement_key",
        "audit_event_type",
        "permission_key_template",
        "capacity_key",
        "capacity_not_applicable_reason",
        "quota_meter_key",
        "access_audit_event_type",
    ):
        if name in payload:
            _require_string(
                payload[name],
                label=f"{label}.{name}",
                allow_empty=name
                not in {"key", "description", "permission_key_template"},
            )
    tuple_fields = {
        "actions",
        "capacity_operations",
        "capacity_exempt_operations",
        "allowed_roles",
        "engine_required_actions",
        "read_models",
        "write_models",
        "api_routes",
        "safety_notes",
    }
    normalized = dict(payload)
    raw_action_input_schemas = normalized.get("action_input_schemas", {})
    if not isinstance(raw_action_input_schemas, dict):
        raise ModuleManifestError(f"{label}.action_input_schemas must be an object")
    for action, schema in raw_action_input_schemas.items():
        if action not in payload.get("actions", []):
            raise ModuleManifestError(
                f"{label}.action_input_schemas.{action} is not a declared action"
            )
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise ModuleManifestError(
                f"{label}.action_input_schemas.{action} must be an object schema"
            )
    for name in tuple_fields:
        if name in normalized:
            normalized[name] = _string_tuple(normalized[name], label=f"{label}.{name}")
    try:
        capability = CapabilityContract(**normalized)
    except TypeError as exc:
        raise ModuleManifestError(f"{label} is invalid: {exc}") from exc
    if not capability.key:
        raise ModuleManifestError(f"{label}.key must be a non-empty string")
    if capability.actions:
        if not capability.entitlement_key:
            raise ModuleManifestError(
                f"{label}.entitlement_key is required for actions"
            )
        if not capability.audit_event_type:
            raise ModuleManifestError(
                f"{label}.audit_event_type is required for actions"
            )
        if any(action in {"write", "apply"} for action in capability.actions):
            if not (
                capability.capacity_key
                or capability.quota_meter_key
                or capability.capacity_not_applicable_reason
            ):
                raise ModuleManifestError(
                    f"{label} mutating actions require capacity or quota metadata"
                )
    return capability


def _module_contract(raw: Any, *, label: str) -> ModuleContract:
    payload = _require_mapping(raw, label=label)
    known = {field.name for field in fields(ModuleContract)}
    unknown = sorted(set(payload) - known)
    if unknown:
        raise ModuleManifestError(f"{label} has unknown fields: {', '.join(unknown)}")
    for name in ("key", "label", "owner", "status", "description"):
        _require_string(payload.get(name), label=f"{label}.{name}")
    normalized = dict(payload)
    for name in (
        "backend_apps",
        "frontend_routes",
        "owned_models",
        "depends_on",
        "migration_notes",
    ):
        if name in normalized:
            normalized[name] = _string_tuple(normalized[name], label=f"{label}.{name}")
    capabilities = normalized.get("exposed_capabilities", [])
    if not isinstance(capabilities, list):
        raise ModuleManifestError(f"{label}.exposed_capabilities must be an array")
    normalized["exposed_capabilities"] = tuple(
        _capability_contract(item, label=f"{label}.exposed_capabilities[{index}]")
        for index, item in enumerate(capabilities)
    )
    try:
        return ModuleContract(**normalized)
    except TypeError as exc:
        raise ModuleManifestError(f"{label} is invalid: {exc}") from exc


def _architecture_capability_projections(
    value: Any,
    *,
    label: str,
    expected_keys: tuple[str, ...],
) -> Mapping[str, ArchitectureCapabilityProjection]:
    raw = _require_mapping(value, label=label)
    if set(raw) != set(expected_keys):
        raise ModuleManifestError(
            f"{label} keys must exactly match exposed capability keys"
        )
    projections: dict[str, ArchitectureCapabilityProjection] = {}
    for key in expected_keys:
        row_label = f"{label}.{key}"
        row = _require_mapping(raw.get(key), label=row_label)
        unknown = sorted(set(row) - {"owning_module", "required_gates", "paths"})
        if unknown:
            raise ModuleManifestError(
                f"{row_label} has unknown fields: {', '.join(unknown)}"
            )
        missing = sorted({"owning_module", "required_gates", "paths"} - set(row))
        if missing:
            raise ModuleManifestError(
                f"{row_label} is missing required fields: {', '.join(missing)}"
            )
        projections[key] = ArchitectureCapabilityProjection(
            owning_module=_require_string(
                row["owning_module"], label=f"{row_label}.owning_module"
            ),
            required_gates=_string_tuple(
                row["required_gates"], label=f"{row_label}.required_gates"
            ),
            paths=_string_tuple(row["paths"], label=f"{row_label}.paths"),
        )
    return MappingProxyType(projections)


def _load_one(runtime_key: str, raw: Any) -> ModuleManifest:
    label = f"modules.{runtime_key}"
    payload = _require_mapping(raw, label=label)
    known_fields = {
        "generated",
        "default_enabled",
        "runtime_key",
        "architecture_unit",
        "surface",
        "aliases",
        "contract",
        "architecture_capabilities",
        "handler_actions",
        "navigation",
        "access_policy_key",
        "roles",
        "feature_flags",
        "events",
        "usage",
        "constraints",
    }
    unknown = sorted(set(payload) - known_fields)
    if unknown:
        raise ModuleManifestError(f"{label} has unknown fields: {', '.join(unknown)}")
    missing = sorted(known_fields - set(payload))
    if missing:
        raise ModuleManifestError(
            f"{label} is missing required fields: {', '.join(missing)}"
        )
    declared_key = _require_string(
        payload.get("runtime_key"), label=f"{label}.runtime_key"
    )
    if runtime_key != declared_key:
        raise ModuleManifestError(
            f"{label}.runtime_key must match its manifest key {runtime_key!r}"
        )
    contract = _module_contract(payload.get("contract"), label=f"{label}.contract")
    if contract.key != runtime_key:
        raise ModuleManifestError(f"{label}.contract.key must equal runtime_key")
    generated = _require_bool(payload["generated"], label=f"{label}.generated")
    default_enabled = _require_bool(
        payload["default_enabled"], label=f"{label}.default_enabled"
    )
    if generated and default_enabled:
        raise ModuleManifestError(f"{label} generated modules must default disabled")
    if generated and contract.status != "draft":
        raise ModuleManifestError(f"{label} generated modules must use draft status")

    handler_rows = payload.get("handler_actions")
    if not isinstance(handler_rows, list):
        raise ModuleManifestError(f"{label}.handler_actions must be an array")
    handlers: list[tuple[str, str]] = []
    for index, row in enumerate(handler_rows):
        if not isinstance(row, list) or len(row) != 2:
            raise ModuleManifestError(
                f"{label}.handler_actions[{index}] must be [capability, action]"
            )
        capability_key, action = row
        for part_name, part in (("capability", capability_key), ("action", action)):
            _require_string(part, label=f"{label}.handler_actions[{index}].{part_name}")
            if "." in part or ":" in part:
                raise ModuleManifestError(
                    f"{label}.handler_actions[{index}] must be symbolic, not an import path"
                )
        handlers.append((capability_key, action))

    declared_actions = tuple(
        (capability.key, action)
        for capability in contract.exposed_capabilities
        for action in capability.actions
    )
    if tuple(handlers) != declared_actions:
        raise ModuleManifestError(
            f"{label}.handler_actions must exactly match declared capability actions"
        )

    usage_raw = _require_mapping(payload["usage"], label=f"{label}.usage")
    usage = MappingProxyType(
        {
            key: _mapping_of_strings(value, label=f"{label}.usage.{key}")
            for key, value in usage_raw.items()
        }
    )
    constraints_raw = _require_mapping(
        payload["constraints"], label=f"{label}.constraints"
    )
    constraints = MappingProxyType(
        {
            key: _string_tuple(value, label=f"{label}.constraints.{key}")
            for key, value in constraints_raw.items()
        }
    )
    capability_manifests = tuple(
        CapabilityManifest(
            key=item.key,
            actions=item.actions,
            entitlement_key=item.entitlement_key,
            audit_event_type=item.audit_event_type,
            access_audit_event_type=item.access_audit_event_type,
            capacity_key=item.capacity_key,
            quota_meter_key=item.quota_meter_key,
        )
        for item in contract.exposed_capabilities
    )
    architecture_capabilities = _architecture_capability_projections(
        payload["architecture_capabilities"],
        label=f"{label}.architecture_capabilities",
        expected_keys=tuple(item.key for item in contract.exposed_capabilities),
    )
    return ModuleManifest(
        generated=generated,
        default_enabled=default_enabled,
        runtime_key=runtime_key,
        architecture_unit=_require_string(
            payload.get("architecture_unit"), label=f"{label}.architecture_unit"
        ),
        surface=_require_string(payload.get("surface"), label=f"{label}.surface"),
        aliases=_string_tuple(payload["aliases"], label=f"{label}.aliases"),
        contract=contract,
        capabilities=capability_manifests,
        architecture_capabilities=architecture_capabilities,
        handler_actions=tuple(handlers),
        navigation=_mapping_of_strings(
            payload["navigation"], label=f"{label}.navigation"
        ),
        access_policy_key=_require_string(
            payload.get("access_policy_key"), label=f"{label}.access_policy_key"
        ),
        roles=_string_tuple(payload["roles"], label=f"{label}.roles"),
        feature_flags=_string_tuple(
            payload["feature_flags"], label=f"{label}.feature_flags"
        ),
        events=_string_tuple(payload["events"], label=f"{label}.events"),
        usage=usage,
        constraints=constraints,
    )


def load_module_manifests(
    path: str | Path = DEFAULT_MANIFEST_PATH,
) -> Mapping[str, ModuleManifest]:
    """Load trusted repository declarations without Django or runtime imports."""

    manifest_path = Path(path)
    try:
        document = json.loads(
            manifest_path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_fields,
        )
    except ModuleManifestError:
        raise
    except (OSError, json.JSONDecodeError) as exc:
        raise ModuleManifestError(
            f"cannot load module manifest {manifest_path}: {exc}"
        ) from exc
    root = _require_mapping(document, label="module manifest")
    unknown = sorted(set(root) - {"schema_version", "modules"})
    if unknown:
        raise ModuleManifestError(
            f"module manifest has unknown fields: {', '.join(unknown)}"
        )
    if set(root) != {"schema_version", "modules"}:
        raise ModuleManifestError("module manifest requires schema_version and modules")
    if (
        not isinstance(root["schema_version"], int)
        or isinstance(root["schema_version"], bool)
        or root["schema_version"] != 1
    ):
        raise ModuleManifestError("module manifest schema_version must be 1")
    modules = _require_mapping(root["modules"], label="modules")
    for key in modules:
        _require_string(key, label="module manifest module key")
    loaded = {key: _load_one(key, value) for key, value in modules.items()}
    return MappingProxyType(loaded)


def build_module_contract(manifest: ModuleManifest) -> ModuleContract:
    """Return the already-validated immutable runtime contract."""

    return manifest.contract


def build_module_contracts(
    manifests: Mapping[str, ModuleManifest],
) -> Mapping[str, ModuleContract]:
    """Project every canonical manifest row into one immutable runtime mapping."""

    contracts: dict[str, ModuleContract] = {}
    for runtime_key, manifest in manifests.items():
        if runtime_key != manifest.runtime_key or runtime_key != manifest.contract.key:
            raise ModuleManifestError(
                f"manifest runtime key {runtime_key!r} does not match its contract"
            )
        if runtime_key in contracts:
            raise ModuleManifestError(f"duplicate runtime module key: {runtime_key}")
        contracts[runtime_key] = build_module_contract(manifest)
    return MappingProxyType(contracts)
