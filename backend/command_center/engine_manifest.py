"""Immutable, filesystem-only engine declarations for Command Center."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import MISSING, dataclass, fields
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from .contracts import EngineContract, EngineRuntimeContract

DEFAULT_MANIFEST_PATH = Path(__file__).with_name("engine_manifest.json")


class EngineManifestError(ValueError):
    """Raised when an engine manifest cannot safely become runtime contracts."""


class ImmutableContractMapping(dict[str, Any]):
    """Read-only dict compatible with the registry's dataclass serializer."""

    def _immutable(self, *args: Any, **kwargs: Any) -> None:
        raise TypeError("engine manifest contract mappings are immutable")

    __delitem__ = _immutable
    __setitem__ = _immutable
    clear = _immutable
    pop = _immutable
    popitem = _immutable
    setdefault = _immutable
    update = _immutable

    def __deepcopy__(self, memo: dict[int, Any]) -> dict[str, Any]:
        return {key: deepcopy(value, memo) for key, value in self.items()}


@dataclass(frozen=True)
class EngineManifestDeclaration:
    generated: bool
    default_enabled: bool
    contract: EngineContract


@dataclass(frozen=True)
class EngineRuntimeManifestDeclaration:
    generated: bool
    contract: EngineRuntimeContract


@dataclass(frozen=True)
class EngineManifest:
    engines: Mapping[str, EngineManifestDeclaration]
    engine_runtimes: Mapping[str, EngineRuntimeManifestDeclaration]


def _reject_duplicate_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise EngineManifestError(f"duplicate field {key}")
        result[key] = value
    return result


def _require_mapping(value: Any, *, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise EngineManifestError(f"{label} must be an object")
    return value


def _require_bool(value: Any, *, label: str) -> bool:
    if not isinstance(value, bool):
        raise EngineManifestError(f"{label} must be a boolean")
    return value


def _require_string(value: Any, *, label: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise EngineManifestError(f"{label} must be a trimmed non-empty string")
    return value


def _string_tuple(value: Any, *, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item or item.strip() != item for item in value
    ):
        raise EngineManifestError(f"{label} must be an array of trimmed non-empty strings")
    if len(value) != len(set(value)):
        raise EngineManifestError(f"{label} must not contain duplicates")
    return tuple(value)


def _freeze_json(value: Any, *, label: str) -> Any:
    if isinstance(value, dict):
        frozen: dict[str, Any] = {}
        for key, item in value.items():
            _require_string(key, label=f"{label} key")
            frozen[key] = _freeze_json(item, label=f"{label}.{key}")
        return ImmutableContractMapping(frozen)
    if isinstance(value, list):
        return tuple(
            _freeze_json(item, label=f"{label}[{index}]") for index, item in enumerate(value)
        )
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise EngineManifestError(f"{label} contains an unsupported value")


def _typed_contract(
    raw: Any,
    *,
    label: str,
    contract_type: type[EngineContract] | type[EngineRuntimeContract],
) -> EngineContract | EngineRuntimeContract:
    payload = _require_mapping(raw, label=label)
    known = {field.name for field in fields(contract_type)}
    unknown = sorted(set(payload) - known)
    if unknown:
        raise EngineManifestError(f"{label} has unknown fields: {', '.join(unknown)}")

    required = {
        field.name
        for field in fields(contract_type)
        if field.default is MISSING and field.default_factory is MISSING
    }
    missing = sorted(required - set(payload))
    if missing:
        raise EngineManifestError(f"{label} is missing required fields: {', '.join(missing)}")

    normalized = dict(payload)
    tuple_fields = {
        field.name
        for field in fields(contract_type)
        if field.name
        not in {
            "key",
            "label",
            "status",
            "outcome",
            "description",
            "engine_key",
        }
    }
    mapping_tuple_fields = {"feature_flag_requirements", "capacity_requirements"}
    for name in tuple_fields:
        if name not in normalized:
            continue
        if name in mapping_tuple_fields:
            if not isinstance(normalized[name], list) or any(
                not isinstance(item, dict) for item in normalized[name]
            ):
                raise EngineManifestError(f"{label}.{name} must be an array of objects")
            normalized[name] = tuple(
                _freeze_json(item, label=f"{label}.{name}[{index}]")
                for index, item in enumerate(normalized[name])
            )
        else:
            normalized[name] = _string_tuple(normalized[name], label=f"{label}.{name}")
    for name in {"key", "label", "status", "outcome", "description", "engine_key"}:
        if name in normalized:
            normalized[name] = _require_string(normalized[name], label=f"{label}.{name}")
    try:
        return contract_type(**normalized)
    except TypeError as exc:
        raise EngineManifestError(f"{label} is invalid: {exc}") from exc


def _load_engine(key: str, raw: Any) -> EngineManifestDeclaration:
    label = f"engines.{key}"
    payload = _require_mapping(raw, label=label)
    expected = {"generated", "default_enabled", "contract"}
    if set(payload) != expected:
        unknown = sorted(set(payload) - expected)
        missing = sorted(expected - set(payload))
        detail = []
        if unknown:
            detail.append(f"unknown fields: {', '.join(unknown)}")
        if missing:
            detail.append(f"missing fields: {', '.join(missing)}")
        raise EngineManifestError(f"{label} has {'; '.join(detail)}")
    generated = _require_bool(payload["generated"], label=f"{label}.generated")
    default_enabled = _require_bool(payload["default_enabled"], label=f"{label}.default_enabled")
    contract = _typed_contract(
        payload["contract"], label=f"{label}.contract", contract_type=EngineContract
    )
    assert isinstance(contract, EngineContract)
    if contract.key != key:
        raise EngineManifestError(f"{label}.contract.key must match manifest key {key!r}")
    if generated and default_enabled:
        raise EngineManifestError(f"{label} generated engines must default disabled")
    if generated and contract.status != "draft":
        raise EngineManifestError(f"{label} generated engines must use draft status")
    return EngineManifestDeclaration(
        generated=generated,
        default_enabled=default_enabled,
        contract=contract,
    )


def _load_runtime(key: str, raw: Any) -> EngineRuntimeManifestDeclaration:
    label = f"engine_runtimes.{key}"
    payload = _require_mapping(raw, label=label)
    expected = {"generated", "contract"}
    if set(payload) != expected:
        unknown = sorted(set(payload) - expected)
        missing = sorted(expected - set(payload))
        detail = []
        if unknown:
            detail.append(f"unknown fields: {', '.join(unknown)}")
        if missing:
            detail.append(f"missing fields: {', '.join(missing)}")
        raise EngineManifestError(f"{label} has {'; '.join(detail)}")
    generated = _require_bool(payload["generated"], label=f"{label}.generated")
    contract = _typed_contract(
        payload["contract"],
        label=f"{label}.contract",
        contract_type=EngineRuntimeContract,
    )
    assert isinstance(contract, EngineRuntimeContract)
    if contract.key != key:
        raise EngineManifestError(f"{label}.contract.key must match manifest key {key!r}")
    if generated and contract.status != "draft":
        raise EngineManifestError(f"{label} generated runtimes must use draft status")
    return EngineRuntimeManifestDeclaration(generated=generated, contract=contract)


def load_engine_manifest(path: str | Path = DEFAULT_MANIFEST_PATH) -> EngineManifest:
    """Load trusted repository declarations without Django, database, or network work."""

    manifest_path = Path(path)
    try:
        document = json.loads(
            manifest_path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_fields,
        )
    except EngineManifestError:
        raise
    except (OSError, json.JSONDecodeError) as exc:
        raise EngineManifestError(f"cannot load engine manifest {manifest_path}: {exc}") from exc
    root = _require_mapping(document, label="engine manifest")
    expected = {"schema_version", "engines", "engine_runtimes"}
    if set(root) != expected:
        raise EngineManifestError(
            "engine manifest requires only schema_version, engines, and engine_runtimes"
        )
    if (
        not isinstance(root["schema_version"], int)
        or isinstance(root["schema_version"], bool)
        or root["schema_version"] != 1
    ):
        raise EngineManifestError("engine manifest schema_version must be 1")
    raw_engines = _require_mapping(root["engines"], label="engines")
    raw_runtimes = _require_mapping(root["engine_runtimes"], label="engine_runtimes")
    engines = {
        _require_string(key, label="engine manifest engine key"): _load_engine(key, value)
        for key, value in raw_engines.items()
    }
    runtimes = {
        _require_string(key, label="engine manifest runtime key"): _load_runtime(key, value)
        for key, value in raw_runtimes.items()
    }
    for key, declaration in runtimes.items():
        if declaration.contract.engine_key not in engines:
            raise EngineManifestError(
                f"engine_runtimes.{key} references unknown engine "
                f"{declaration.contract.engine_key!r}"
            )
        engine_declaration = engines[declaration.contract.engine_key]
        if declaration.generated != engine_declaration.generated:
            raise EngineManifestError(
                f"engine_runtimes.{key}.generated must match its engine declaration"
            )
    runtime_keys_by_engine: dict[str, list[str]] = {key: [] for key in engines}
    for key, declaration in runtimes.items():
        runtime_keys_by_engine[declaration.contract.engine_key].append(key)
    for key, runtime_keys in runtime_keys_by_engine.items():
        if len(runtime_keys) != 1:
            raise EngineManifestError(
                f"engines.{key} must declare exactly one runtime; found "
                f"{len(runtime_keys)}"
            )
    return EngineManifest(
        engines=MappingProxyType(engines),
        engine_runtimes=MappingProxyType(runtimes),
    )


def build_engine_contracts(manifest: EngineManifest) -> Mapping[str, EngineContract]:
    """Project validated declarations to immutable runtime engine contracts."""

    return MappingProxyType(
        {key: declaration.contract for key, declaration in manifest.engines.items()}
    )


def build_engine_runtime_contracts(
    manifest: EngineManifest,
) -> Mapping[str, EngineRuntimeContract]:
    """Project validated declarations to immutable runtime contracts."""

    return MappingProxyType(
        {key: declaration.contract for key, declaration in manifest.engine_runtimes.items()}
    )
