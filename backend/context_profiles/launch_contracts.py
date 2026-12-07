"""Closed launch policy and transient server-side authoring data.

Normalization stays gate-independent. These carriers cannot grant authority:
Aria must independently recover current authority on every consumption.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Annotated, Any, Literal, Mapping, Protocol, runtime_checkable
from uuid import UUID

from django.conf import settings
from pydantic import BaseModel, ConfigDict, Field, ValidationError

LAUNCH_REQUIREMENTS_SCHEMA_V2 = "context-profile-launch.v2"
_LAUNCH_REQUIREMENT_KEYS_V2 = {
    "schema_version",
    "required_context_source_keys",
    "knowledge_context",
}
_KNOWLEDGE_CONTEXT_KEYS = {
    "interface_identity",
    "version",
    "operation",
    "intent",
    "evidence_policy",
    "time_horizon_seconds",
    "budgets",
    "source_weights",
}
_KNOWLEDGE_BUDGET_LIMITS = {
    "max_objects": 100,
    "max_depth": 3,
    "max_live_reads": 20,
    "max_latency_ms": 30_000,
    "max_cost_usd": 10.0,
    "max_context_tokens": 12_000,
}
_MAX_TIME_HORIZON_SECONDS = 31_536_000


class ContextProfileSelectionError(RuntimeError):
    """Safe typed failure. Details contain counts only, never tenant content or IDs."""

    def __init__(self, reason_code: str, details: Mapping[str, Any] | None = None):
        self.reason_code = reason_code
        self.details = dict(details or {})
        super().__init__(f"Context Profile readiness failed: {reason_code}.")

    def __str__(self) -> str:
        return f"Context Profile readiness failed: {self.reason_code}."


def _stable_text(value: Any, *, field: str, maximum: int = 240) -> str:
    normalized = str(value or "").strip()
    if not normalized or len(normalized) > maximum:
        raise ContextProfileSelectionError("context_profile_unreadable")
    return normalized


def _positive_number(value: Any, *, maximum: float) -> int | float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or value <= 0
        or value > maximum
    ):
        raise ContextProfileSelectionError("context_profile_unreadable")
    return value


def normalize_knowledge_context_contract(value: Any) -> dict[str, Any]:
    """Normalize the closed v2 binding without resolving Knowledge storage."""

    if not isinstance(value, Mapping) or set(value) != _KNOWLEDGE_CONTEXT_KEYS:
        raise ContextProfileSelectionError("context_profile_unreadable")
    if (
        value.get("interface_identity") != "organization_knowledge.knowledge.operational-context"
        or value.get("version") != "v1"
        or value.get("operation") != "prepare_context"
    ):
        raise ContextProfileSelectionError("context_profile_unreadable")
    evidence_policy = value.get("evidence_policy")
    if (
        not isinstance(evidence_policy, Mapping)
        or set(evidence_policy) != {"accepted_only", "include_predictions"}
        or evidence_policy.get("accepted_only") is not True
        or evidence_policy.get("include_predictions") is not False
    ):
        raise ContextProfileSelectionError("context_profile_unreadable")
    budgets = value.get("budgets")
    if not isinstance(budgets, Mapping) or set(budgets) != set(_KNOWLEDGE_BUDGET_LIMITS):
        raise ContextProfileSelectionError("context_profile_unreadable")
    normalized_budgets = {
        key: _positive_number(budgets.get(key), maximum=maximum)
        for key, maximum in _KNOWLEDGE_BUDGET_LIMITS.items()
    }
    for integer_key in (
        "max_objects",
        "max_depth",
        "max_live_reads",
        "max_latency_ms",
        "max_context_tokens",
    ):
        if not isinstance(normalized_budgets[integer_key], int):
            raise ContextProfileSelectionError("context_profile_unreadable")
    weights = value.get("source_weights")
    if (
        not isinstance(weights, Mapping)
        or len(weights) > 100
        or any(
            not isinstance(key, str) or not key.strip() or len(key.strip()) > 120 for key in weights
        )
        or any(
            not isinstance(weight, (int, float))
            or isinstance(weight, bool)
            or weight < 0
            or weight > 1
            for weight in weights.values()
        )
    ):
        raise ContextProfileSelectionError("context_profile_unreadable")
    normalized_weights = {key.strip(): float(weights[key]) for key in sorted(weights)}
    if len(normalized_weights) != len(weights):
        raise ContextProfileSelectionError("context_profile_unreadable")
    return {
        "interface_identity": value["interface_identity"],
        "version": "v1",
        "operation": "prepare_context",
        "intent": _stable_text(value.get("intent"), field="intent", maximum=200),
        "evidence_policy": {
            "accepted_only": True,
            "include_predictions": False,
        },
        "time_horizon_seconds": int(
            _positive_number(
                value.get("time_horizon_seconds"),
                maximum=_MAX_TIME_HORIZON_SECONDS,
            )
        ),
        "budgets": normalized_budgets,
        "source_weights": normalized_weights,
    }


LAUNCH_REQUIREMENTS_SCHEMA_V3 = "context-profile-launch.v3"
LaunchPurpose = Literal["operational", "collaborative_authoring"]


class _ClosedContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class KnowledgeEvidencePolicy(_ClosedContract):
    accepted_only: Literal[True]
    include_predictions: Literal[False]


class KnowledgeBudgets(_ClosedContract):
    max_objects: int
    max_depth: int
    max_live_reads: int
    max_latency_ms: int
    max_cost_usd: int | float
    max_context_tokens: int


class KnowledgeContextContract(_ClosedContract):
    interface_identity: Literal["organization_knowledge.knowledge.operational-context"]
    version: Literal["v1"]
    operation: Literal["prepare_context"]
    intent: str
    evidence_policy: KnowledgeEvidencePolicy
    time_horizon_seconds: int
    budgets: KnowledgeBudgets
    source_weights: dict[str, float]


class ContextProfileLaunchV2(_ClosedContract):
    schema_version: Literal["context-profile-launch.v2"]
    required_context_source_keys: list[str]
    knowledge_context: KnowledgeContextContract


class ContextProfileLaunchV3(_ClosedContract):
    schema_version: Literal["context-profile-launch.v3"]
    required_context_source_keys: list[str]
    knowledge_context: KnowledgeContextContract
    authoring_required_context_source_keys: list[str]


ContextProfileLaunchContract = Annotated[
    ContextProfileLaunchV2 | ContextProfileLaunchV3, Field(discriminator="schema_version")
]


def parse_launch_contract(value: Mapping[str, object]) -> ContextProfileLaunchContract:
    """Preserve the v2 normalizer's order, whitespace, numeric and error rules."""
    if not isinstance(value, dict):
        raise ContextProfileSelectionError("context_profile_unreadable")
    version = value.get("schema_version")
    keys = _LAUNCH_REQUIREMENT_KEYS_V2
    if version == LAUNCH_REQUIREMENTS_SCHEMA_V3:
        keys = keys | {"authoring_required_context_source_keys"}
    elif version != LAUNCH_REQUIREMENTS_SCHEMA_V2:
        raise ContextProfileSelectionError("context_profile_unreadable")
    if set(value) != keys:
        raise ContextProfileSelectionError("context_profile_unreadable")

    def sources(field: str) -> list[str]:
        raw = value.get(field)
        if not isinstance(raw, list) or any(
            not isinstance(item, str) or not item.strip() for item in raw
        ):
            raise ContextProfileSelectionError("context_profile_unreadable")
        return list(dict.fromkeys(item.strip() for item in raw))

    knowledge = normalize_knowledge_context_contract(value.get("knowledge_context"))
    try:
        if version == LAUNCH_REQUIREMENTS_SCHEMA_V3:
            return ContextProfileLaunchV3(
                schema_version=version,
                required_context_source_keys=sources("required_context_source_keys"),
                knowledge_context=KnowledgeContextContract.model_validate(knowledge),
                authoring_required_context_source_keys=sources(
                    "authoring_required_context_source_keys"
                ),
            )
        return ContextProfileLaunchV2(
            schema_version=LAUNCH_REQUIREMENTS_SCHEMA_V2,
            required_context_source_keys=sources("required_context_source_keys"),
            knowledge_context=KnowledgeContextContract.model_validate(knowledge),
        )
    except ValidationError as exc:
        raise ContextProfileSelectionError("context_profile_unreadable") from exc


class ContextProfileWriteAdmissionError(RuntimeError):
    def __init__(self, reason_code: str):
        self.reason_code = reason_code
        super().__init__(reason_code)


def collaborative_authoring_enabled() -> bool:
    enabled = getattr(settings, "COLLABORATIVE_AUTHORING_ENABLED", False)
    if type(enabled) is not bool:
        raise ContextProfileWriteAdmissionError("invalid_configuration")
    return enabled


def launch_schema_version(value: object) -> str | None:
    if isinstance(value, Mapping) and isinstance(value.get("schema_version"), str):
        return value["schema_version"]
    return None


def require_profile_write_admission(
    *, stored_schema_version: str | None, effective_schema_version: str | None,
    authoring_enabled: bool,
) -> None:
    if type(authoring_enabled) is not bool:
        raise ContextProfileWriteAdmissionError("invalid_configuration")
    if not authoring_enabled and LAUNCH_REQUIREMENTS_SCHEMA_V3 in (
        stored_schema_version, effective_schema_version,
    ):
        raise ContextProfileWriteAdmissionError("context_profile_v3_write_disabled")


@dataclass(frozen=True)
class NormalizedProfileBinding:
    context_profile_id: UUID
    context_profile_revision: int
    campaign_context: Mapping[str, str]
    context_binding_checksum: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.context_profile_id, UUID)
            or type(self.context_profile_revision) is not int
            or self.context_profile_revision < 1
            or not isinstance(self.campaign_context, Mapping)
            or any(not isinstance(k, str) or not isinstance(v, str)
                   for k, v in self.campaign_context.items())
            or not isinstance(self.context_binding_checksum, str)
            or not re.fullmatch(r"[0-9a-f]{64}", self.context_binding_checksum)
        ):
            raise ContextProfileSelectionError("context_profile_authoring_invalid")
        # Shape only: Outbound owns the six-field campaign policy and checksum.
        object.__setattr__(self, "campaign_context", MappingProxyType(dict(self.campaign_context)))


@dataclass(frozen=True)
class LaunchRuntimeIdentity:
    organization_id: UUID
    actor_id: int
    session_id: UUID
    run_record_id: UUID
    run_key: str
    execution_id: UUID
    profile_id: UUID
    profile_revision: int
    engine_key: str
    surface_key: str

    def __post_init__(self) -> None:
        if (
            any(not isinstance(value, UUID) for value in (
                self.organization_id, self.session_id, self.run_record_id,
                self.execution_id, self.profile_id,
            ))
            or type(self.actor_id) is not int or self.actor_id < 1
            or type(self.profile_revision) is not int or self.profile_revision < 1
            or any(not isinstance(value, str) or not value.strip()
                   for value in (self.run_key, self.engine_key, self.surface_key))
            or len(self.run_key) > 160
        ):
            raise ContextProfileSelectionError("context_profile_authoring_invalid")


@dataclass(frozen=True)
class CurrentAuthoringAuthority:
    identity: LaunchRuntimeIdentity
    lifecycle_phase: str
    permitted_operations: frozenset[str]
    admitted_operations: frozenset[str]
    profile_binding: NormalizedProfileBinding


@runtime_checkable
class AuthoringLaunchValidator(Protocol):
    def current_authority(self) -> CurrentAuthoringAuthority:
        ...


@dataclass(frozen=True, init=False)
class _AuthoringLaunchBinding:
    identity: LaunchRuntimeIdentity
    initial_lifecycle_phase: str
    permitted_operations: frozenset[str]
    profile_binding: NormalizedProfileBinding

    @classmethod
    def _from_authority(cls, authority: CurrentAuthoringAuthority) -> _AuthoringLaunchBinding:
        _validate_authority_shape(authority)
        instance = object.__new__(cls)
        object.__setattr__(instance, "identity", authority.identity)
        object.__setattr__(instance, "initial_lifecycle_phase", authority.lifecycle_phase)
        object.__setattr__(instance, "permitted_operations", authority.permitted_operations)
        object.__setattr__(instance, "profile_binding", authority.profile_binding)
        return instance


@dataclass(frozen=True, init=False)
class AuthoringLaunchAdmission:
    binding: _AuthoringLaunchBinding
    validator: AuthoringLaunchValidator

    @classmethod
    def _from_validator(cls, validator: AuthoringLaunchValidator) -> AuthoringLaunchAdmission:
        """Internal Aria issuance after authenticated recovery; never a wire factory."""
        if not isinstance(validator, AuthoringLaunchValidator):
            raise ContextProfileSelectionError("context_profile_authoring_invalid")
        authority = validator.current_authority()
        instance = object.__new__(cls)
        object.__setattr__(instance, "binding", _AuthoringLaunchBinding._from_authority(authority))
        object.__setattr__(instance, "validator", validator)
        return instance


@dataclass(frozen=True)
class EffectiveLaunchRequirements:
    schema_version: Literal["context-profile-launch.v2", "context-profile-launch.v3"]
    purpose: LaunchPurpose
    required_context_source_keys: tuple[str, ...]
    profile_id: UUID
    profile_revision: int


# Membership only, never a lifecycle-to-tool permission table. The vocabulary
# grows with the collaborative toolset: context that expands the brief (an
# operator upload routed to the candidate pipeline, a permissioned landing-page
# read) is a collaborative operation like any other, and each keeps its own guard.
_COLLABORATIVE_OPERATIONS = frozenset({
    "publish_collaborative_brief", "read_brief_source", "publish_brief_question",
    "publish_collaborative_plan", "publish_collaborative_preview",
    "record_motion_brief_upload", "research_motion_landing_page",
    "read_supplied_copy", "publish_supplied_copy_plan",
})


def _require_operation_set(value: object) -> None:
    if type(value) is not frozenset or not value or not value <= _COLLABORATIVE_OPERATIONS:
        raise ContextProfileSelectionError("context_profile_authoring_invalid")


def _validate_authority_shape(authority: CurrentAuthoringAuthority) -> None:
    if (
        type(authority) is not CurrentAuthoringAuthority
        or type(authority.identity) is not LaunchRuntimeIdentity
        or type(authority.profile_binding) is not NormalizedProfileBinding
        or not isinstance(authority.lifecycle_phase, str) or not authority.lifecycle_phase.strip()
        or authority.profile_binding.context_profile_id != authority.identity.profile_id
        or authority.profile_binding.context_profile_revision != authority.identity.profile_revision
    ):
        raise ContextProfileSelectionError("context_profile_authoring_invalid")
    _require_operation_set(authority.permitted_operations)
    _require_operation_set(authority.admitted_operations)
    if not authority.admitted_operations <= authority.permitted_operations:
        raise ContextProfileSelectionError("context_profile_authoring_invalid")
