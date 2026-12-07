"""Versioned action contracts for the one Command Center capability door.

This module is intentionally safe to import before Django is initialized.  The
runtime architecture is loaded lazily when the catalog is first inspected.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any, ClassVar, Iterable, Mapping, TypeAlias

from command_center.capability_catalog import ACTION_DECLARATIONS, VERSIONED_ACTION_DECLARATIONS

JsonSchema: TypeAlias = Mapping[str, Any]

_IDENTITY_RE = re.compile(
    r"^(?P<module>[a-z][a-z0-9_]*)\."
    r"(?P<capability>[a-z][a-z0-9_]*)\."
    r"(?P<action>[a-z][a-z0-9_]*)$"
)
_MODES = frozenset({"sync", "async"})
_EFFECTS = frozenset({"read", "local_write", "provider_write", "async_effect"})
_WRITE_MODE_FLOORS = frozenset({"not_applicable", "read_only", "dry_run", "contract_gated", "live"})


class CapabilitySchemaError(ValueError):
    """Raised when a capability request or result violates its declared schema."""

    def __init__(self, message: str, *, path: str = "$") -> None:
        super().__init__(f"{path}: {message}")
        self.path = path


def _validate_iso_date(value: Any, *, path: str) -> None:
    if not isinstance(value, str):
        return
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise CapabilitySchemaError("must be a real ISO calendar date", path=path) from exc


def _validate_ramp_profile(value: Any, *, path: str) -> None:
    if not isinstance(value, list) or not value:
        return
    first = value[0]
    if isinstance(first, Mapping) and first.get("day") != 1:
        raise CapabilitySchemaError("must start on day 1", path=f"{path}[0].day")

    previous_day = 0
    previous_percent = -1
    for index, stage in enumerate(value):
        if not isinstance(stage, Mapping):
            return
        day_value = stage.get("day")
        percent_value = stage.get("percent")
        if not isinstance(day_value, int) or isinstance(day_value, bool):
            return
        if not isinstance(percent_value, (int, float)) or isinstance(percent_value, bool):
            return
        if day_value <= previous_day:
            raise CapabilitySchemaError(
                "days must increase",
                path=f"{path}[{index}].day",
            )
        if percent_value < previous_percent:
            raise CapabilitySchemaError(
                "percentages must not decrease",
                path=f"{path}[{index}].percent",
            )
        previous_day = day_value
        previous_percent = percent_value

    if previous_percent != 100:
        raise CapabilitySchemaError(
            "must finish at 100 percent",
            path=f"{path}[{len(value) - 1}].percent",
        )


_DOMAIN_VALIDATORS = {
    "iso_date_v1": _validate_iso_date,
    "ramp_profile_v1": _validate_ramp_profile,
}


def _validate_declared_domain(value: Any, schema: JsonSchema, *, path: str) -> None:
    validator_name = schema.get("x-capability-domain-validator")
    if validator_name is None:
        return
    validator = _DOMAIN_VALIDATORS.get(str(validator_name))
    if validator is None:
        raise CapabilitySchemaError("declares an unknown domain validator", path=path)
    validator(value, path=path)


@dataclass(frozen=True, slots=True)
class IdempotencyContract:
    required: bool
    scope: str
    key_source: str

    def __post_init__(self) -> None:
        if self.scope not in {"none", "per_run"}:
            raise ValueError("idempotency scope must be none or per_run")
        if self.required and self.scope != "per_run":
            raise ValueError("required idempotency must use per_run scope")
        if not self.key_source:
            raise ValueError("idempotency key_source must not be blank")


@dataclass(frozen=True, slots=True)
class ReceiptContract:
    required: bool
    statuses: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.required and not self.statuses:
            raise ValueError("required receipts must declare statuses")


@dataclass(frozen=True, slots=True)
class ReadbackContract:
    required: bool
    kind: str

    def __post_init__(self) -> None:
        if self.required and not self.kind:
            raise ValueError("required readback must declare a kind")


@dataclass(frozen=True, slots=True)
class RedactionContract:
    request_fields: tuple[str, ...] = ()
    result_fields: tuple[str, ...] = ()
    error_fields: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ObservabilityContract:
    event_name: str
    trace_fields: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.event_name or not self.trace_fields:
            raise ValueError("observability requires an event_name and trace_fields")


@dataclass(frozen=True, slots=True)
class MixedInitiativeContract:
    """MI-17 through MI-19 tool lifecycle and consequence presentation metadata."""

    intent: str
    progress: str
    consequence: str
    readback: str
    approval: str
    cancellation: str
    artifacts: str

    def __post_init__(self) -> None:
        for field_name in (
            "intent",
            "progress",
            "consequence",
            "readback",
            "approval",
            "cancellation",
            "artifacts",
        ):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"mixed_initiative.{field_name} must be operator-facing text")


@dataclass(frozen=True, slots=True)
class CapabilityActionSpec:
    """The immutable contract for one version of one capability action."""

    schema_version: ClassVar[str] = "capability-action-spec.v1"

    key: str
    version: int
    module_key: str
    capability_key: str
    action: str
    description: str
    request_schema: JsonSchema
    result_schema: JsonSchema
    error_schema: JsonSchema
    effect: str
    mode: str
    write_mode_floor: str
    provider_keys: tuple[str, ...]
    system_grants: tuple[str, ...]
    idempotency: IdempotencyContract
    receipt: ReceiptContract
    readback: ReadbackContract
    redaction: RedactionContract
    observability: ObservabilityContract
    mixed_initiative: MixedInitiativeContract
    handler_key: tuple[str, str, str] = field(init=False)

    def __post_init__(self) -> None:
        match = _IDENTITY_RE.fullmatch(self.key)
        if match is None:
            raise ValueError("capability action key must be namespaced as module.capability.action")
        expected = (self.module_key, self.capability_key, self.action)
        actual = (match["module"], match["capability"], match["action"])
        if actual != expected:
            raise ValueError(f"capability action key {self.key!r} does not match {expected!r}")
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ValueError("capability action version must be a positive integer")
        if not self.description.strip():
            raise ValueError("capability action description must not be blank")
        if self.effect not in _EFFECTS:
            raise ValueError(f"unsupported capability effect {self.effect!r}")
        if self.mode not in _MODES:
            raise ValueError(f"unsupported capability mode {self.mode!r}")
        if self.write_mode_floor not in _WRITE_MODE_FLOORS:
            raise ValueError(f"unsupported write_mode_floor {self.write_mode_floor!r}")
        if self.effect == "read" and self.write_mode_floor != "read_only":
            raise ValueError("read effects must use the read_only write-mode floor")
        if self.effect != "read" and self.write_mode_floor == "read_only":
            raise ValueError("write/effect actions may not use a read_only write-mode floor")
        for schema_name in ("request_schema", "result_schema", "error_schema"):
            schema = getattr(self, schema_name)
            if not isinstance(schema, Mapping) or not schema:
                raise ValueError(f"{schema_name} must be a non-empty JSON schema")
        object.__setattr__(self, "handler_key", expected)

    def to_discovery_payload(self) -> dict[str, Any]:
        payload = asdict(self)
        payload.pop("handler_key", None)
        payload["schema_version"] = self.schema_version
        payload["provider_keys"] = list(self.provider_keys)
        payload["system_grants"] = list(self.system_grants)
        return payload


_REGISTERED_SPECS: dict[tuple[str, int], CapabilityActionSpec] = {}
_BOOTSTRAPPED = False


def _action_spec_from_metadata(
    module: Any,
    capability: Any,
    action: str,
    metadata: Mapping[str, Any],
) -> CapabilityActionSpec:
    key = f"{module.key}.{capability.key}.{action}"
    idempotency = metadata["idempotency"]
    receipt = metadata["receipt"]
    readback = metadata["readback"]
    redaction = metadata["redaction"]
    observability = metadata["observability"]
    mixed_initiative = metadata["mixed_initiative"]
    return CapabilityActionSpec(
        key=key,
        version=metadata["version"],
        module_key=module.key,
        capability_key=capability.key,
        action=action,
        description=capability.description,
        request_schema=dict(metadata["request_schema"]),
        result_schema=dict(metadata["result_schema"]),
        error_schema=dict(metadata["error_schema"]),
        effect=metadata["effect"],
        mode=metadata["mode"],
        write_mode_floor=metadata["write_mode_floor"],
        provider_keys=tuple(metadata["provider_keys"]),
        system_grants=tuple(metadata["system_grants"]),
        idempotency=IdempotencyContract(
            required=idempotency["required"],
            scope=idempotency["scope"],
            key_source=idempotency["key_source"],
        ),
        receipt=ReceiptContract(
            required=receipt["required"],
            statuses=tuple(receipt["statuses"]),
        ),
        readback=ReadbackContract(
            required=readback["required"],
            kind=readback["kind"],
        ),
        redaction=RedactionContract(
            request_fields=tuple(redaction["request_fields"]),
            result_fields=tuple(redaction["result_fields"]),
            error_fields=tuple(redaction["error_fields"]),
        ),
        observability=ObservabilityContract(
            event_name=observability["event_name"],
            trace_fields=tuple(observability["trace_fields"]),
        ),
        mixed_initiative=MixedInitiativeContract(
            intent=mixed_initiative["intent"],
            progress=mixed_initiative["progress"],
            consequence=mixed_initiative["consequence"],
            readback=mixed_initiative["readback"],
            approval=mixed_initiative["approval"],
            cancellation=mixed_initiative["cancellation"],
            artifacts=mixed_initiative["artifacts"],
        ),
    )


def _default_action_spec(module: Any, capability: Any, action: str) -> CapabilityActionSpec:
    key = f"{module.key}.{capability.key}.{action}"
    try:
        metadata = ACTION_DECLARATIONS[key]
    except KeyError as exc:
        raise ValueError(f"capability action {key} has no explicit AIP-02 declaration") from exc
    return _action_spec_from_metadata(module, capability, action, metadata)


def _bootstrap_catalog() -> None:
    global _BOOTSTRAPPED
    if _BOOTSTRAPPED:
        return
    from command_center.registry import get_architecture

    for module in get_architecture().modules.values():
        for capability in module.exposed_capabilities:
            for action in capability.actions:
                spec = _default_action_spec(module, capability, action)
                _REGISTERED_SPECS.setdefault((spec.key, spec.version), spec)
                for (versioned_key, _version), metadata in sorted(
                    VERSIONED_ACTION_DECLARATIONS.items()
                ):
                    if versioned_key != spec.key:
                        continue
                    versioned_spec = _action_spec_from_metadata(
                        module,
                        capability,
                        action,
                        metadata,
                    )
                    _REGISTERED_SPECS.setdefault(
                        (versioned_spec.key, versioned_spec.version),
                        versioned_spec,
                    )
    _BOOTSTRAPPED = True


def register_capability_action_spec(spec: CapabilityActionSpec) -> None:
    """Register an explicit module-owned action contract before runtime use."""

    if not isinstance(spec, CapabilityActionSpec):
        raise TypeError("spec must be a CapabilityActionSpec")
    identity = (spec.key, spec.version)
    existing = _REGISTERED_SPECS.get(identity)
    if existing is not None and existing != spec:
        raise ValueError(
            f"capability action spec already registered for {spec.key} v{spec.version}"
        )
    _REGISTERED_SPECS[identity] = spec


def iter_capability_action_specs() -> tuple[CapabilityActionSpec, ...]:
    _bootstrap_catalog()
    return tuple(sorted(_REGISTERED_SPECS.values(), key=lambda spec: (spec.key, spec.version)))


def get_capability_action_spec(
    key: str,
    version: int | None = None,
) -> CapabilityActionSpec:
    _bootstrap_catalog()
    candidates = [
        spec
        for (registered_key, _), spec in _REGISTERED_SPECS.items()
        if registered_key == key and (version is None or spec.version == version)
    ]
    if not candidates:
        suffix = f" v{version}" if version is not None else ""
        raise KeyError(f"unknown capability action {key!r}{suffix}")
    return max(candidates, key=lambda spec: spec.version)


def validate_capability_action_catalog(
    *,
    handler_keys: Iterable[tuple[str, str, str]] | None = None,
) -> tuple[str, ...]:
    """Return deterministic catalog/architecture/handler parity problems."""

    specs = iter_capability_action_specs()
    problems: list[str] = []
    identities = [(spec.key, spec.version) for spec in specs]
    if len(identities) != len(set(identities)):
        problems.append("capability action catalog contains duplicate key/version identities")

    latest_handler_keys = {
        spec.handler_key
        for spec in specs
        if spec.version == get_capability_action_spec(spec.key).version
    }
    if handler_keys is not None:
        actual = set(handler_keys)
        for missing in sorted(latest_handler_keys - actual):
            problems.append("missing capability handler: " + ".".join(missing))
        for undeclared in sorted(actual - latest_handler_keys):
            problems.append("handler has no capability action spec: " + ".".join(undeclared))
    return tuple(problems)


def validate_json_schema_instance(
    value: Any,
    schema: JsonSchema,
    *,
    path: str = "$",
) -> None:
    """Validate the JSON-Schema subset used by capability action contracts.

    The supported subset is deliberately small and fail-closed: type, enum,
    const, numeric bounds, string length/pattern, array length, required, properties,
    additionalProperties, items, anyOf, oneOf, and the closed set of declared
    capability domain validators. Unsupported schema keywords are metadata only;
    they never relax these checks.
    """

    if "const" in schema and value != schema["const"]:
        raise CapabilitySchemaError(f"must equal {schema['const']!r}", path=path)
    if "enum" in schema and value not in schema["enum"]:
        raise CapabilitySchemaError("must be one of the declared enum values", path=path)

    for combinator in ("oneOf", "anyOf"):
        if combinator in schema:
            matches = 0
            for candidate in schema[combinator]:
                try:
                    validate_json_schema_instance(value, candidate, path=path)
                except CapabilitySchemaError:
                    continue
                matches += 1
            expected = matches == 1 if combinator == "oneOf" else matches >= 1
            if not expected:
                raise CapabilitySchemaError(f"does not satisfy {combinator}", path=path)
            return

    expected_type = schema.get("type")
    type_checks = {
        "object": lambda item: isinstance(item, Mapping),
        "array": lambda item: isinstance(item, list),
        "string": lambda item: isinstance(item, str),
        "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
        "number": lambda item: isinstance(item, (int, float)) and not isinstance(item, bool),
        "boolean": lambda item: isinstance(item, bool),
        "null": lambda item: item is None,
    }
    if expected_type in type_checks and not type_checks[expected_type](value):
        raise CapabilitySchemaError(f"must be {expected_type}", path=path)

    if expected_type == "string" and isinstance(value, str):
        minimum_length = schema.get("minLength")
        maximum_length = schema.get("maxLength")
        pattern = schema.get("pattern")
        if isinstance(minimum_length, int) and len(value) < minimum_length:
            raise CapabilitySchemaError(
                f"must contain at least {minimum_length} characters",
                path=path,
            )
        if isinstance(maximum_length, int) and len(value) > maximum_length:
            raise CapabilitySchemaError(
                f"must contain at most {maximum_length} characters",
                path=path,
            )
        if isinstance(pattern, str) and re.search(pattern, value) is None:
            raise CapabilitySchemaError("must match the declared pattern", path=path)

    if expected_type in {"integer", "number"} and isinstance(value, (int, float)):
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if isinstance(minimum, (int, float)) and value < minimum:
            raise CapabilitySchemaError(f"must be at least {minimum}", path=path)
        if isinstance(maximum, (int, float)) and value > maximum:
            raise CapabilitySchemaError(f"must be at most {maximum}", path=path)

    if expected_type == "object" and isinstance(value, Mapping):
        properties = schema.get("properties", {})
        required = schema.get("required", ())
        for field_name in required:
            if field_name not in value:
                raise CapabilitySchemaError("is required", path=f"{path}.{field_name}")
        additional = schema.get("additionalProperties", True)
        for field_name, field_value in value.items():
            if field_name in properties:
                validate_json_schema_instance(
                    field_value,
                    properties[field_name],
                    path=f"{path}.{field_name}",
                )
            elif additional is False:
                raise CapabilitySchemaError("is not declared", path=f"{path}.{field_name}")
            elif isinstance(additional, Mapping):
                validate_json_schema_instance(
                    field_value,
                    additional,
                    path=f"{path}.{field_name}",
                )
    if expected_type == "array" and isinstance(value, list):
        minimum_items = schema.get("minItems")
        maximum_items = schema.get("maxItems")
        if isinstance(minimum_items, int) and len(value) < minimum_items:
            raise CapabilitySchemaError(
                f"must contain at least {minimum_items} items",
                path=path,
            )
        if isinstance(maximum_items, int) and len(value) > maximum_items:
            raise CapabilitySchemaError(
                f"must contain at most {maximum_items} items",
                path=path,
            )
        if "items" in schema:
            for index, item in enumerate(value):
                validate_json_schema_instance(item, schema["items"], path=f"{path}[{index}]")

    _validate_declared_domain(value, schema, path=path)
