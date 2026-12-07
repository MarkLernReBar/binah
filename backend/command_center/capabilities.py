"""Runtime invocation door for module-owned Command Center capabilities."""

from __future__ import annotations

import hashlib
import re
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable, Mapping, Protocol
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models.signals import post_save
from django.utils import timezone

from licensing.command_center_service import (
    UsageContext,
    command_center_entitlement_enabled,
    command_center_entitlement_read_once,
    command_center_quota_remaining,
    record_command_center_usage,
)
from task_outbox.contracts import (
    CallContext,
    SystemPrincipal,
    UserPrincipal,
    canonical_json,
    canonical_request_hash,
)
from task_outbox.tenant_units import tenant_database_unit
from tenancy.connection_manager import current_tenant_db_alias
from .authority import (
    find_command_center_organization_by_id,
    find_command_center_user_by_id,
    resolve_platform_role,
)

from .capability_specs import (
    CapabilityActionSpec,
    CapabilitySchemaError,
    get_capability_action_spec,
    iter_capability_action_specs,
    validate_json_schema_instance,
)
from .contracts import CapabilityContract
from .feature_gate import resolve_feature_gate
from .models import (
    CapabilityInvocationReceipt,
    ConfigurationAuditEvent,
    EngineEvent,
    EngineRun,
    EngineRunStep,
    PolicyDecision,
)
from .registry import MODULE_MANIFESTS, get_architecture
from .runtime_event_store import (
    bind_organization_in_current_transaction,
    create_configuration_audit_event,
    create_engine_event,
    create_policy_decision,
    evaluate_capacity_request,
    get_policy_decision_for_organization,
    require_organization_id,
)
from .tenant_binding import bound_organization_leg


class CapabilityInvocationError(ValueError):
    """Raised when a capability invocation violates the architecture contract."""


class CapabilityOperationRefused(CapabilityInvocationError):
    """A safe domain refusal that an operator may see without raw error leakage."""


class CapabilityAccessDenied(PermissionError):
    """Raised when a capability invocation is not allowed for the tenant or actor."""

    def __init__(
        self,
        message: str,
        *,
        policy_decision_id: str = "",
        denial_stage: str = "",
        reason_code: str = "",
    ) -> None:
        super().__init__(message)
        self.policy_decision_id = policy_decision_id
        self.denial_stage = denial_stage
        self.reason_code = reason_code


_SEGMENTED_CAPABILITY_LEASE_SECONDS = 900


class CapabilityObjectNotFound(LookupError):
    """Raised when a capability-owned object lookup is scoped but missing."""


@dataclass(frozen=True)
class CapabilityInvocationContext:
    organization: Any
    actor: Any | None
    engine_run: EngineRun | None
    capability: CapabilityContract
    module_key: str
    action: str
    action_version: int = 1
    engine_step: EngineRunStep | None = None
    authority_ref: Any | None = None
    _bound_effect_authority: Any | None = None

    def bound_effect_authority(self) -> Any | None:
        """Return the door-created immutable envelope for durable work."""

        if self.authority_ref is None:
            return None
        if self._bound_effect_authority is None:
            raise CapabilityAccessDenied(
                "authority-bearing durable work lacks a bound effect envelope",
                denial_stage="agentic_policy",
                reason_code="bound_effect_authority_missing",
            )
        return self._bound_effect_authority


@dataclass(frozen=True, slots=True)
class CapabilityReceipt:
    receipt_id: str
    action_key: str
    action_version: int
    organization_id: str
    principal_kind: str
    principal_subject: str
    request_hash: str
    status: str
    effect: str
    mode: str
    write_mode_floor: str
    provider_keys: tuple[str, ...]
    idempotency_key: str
    run_id: str
    step_key: str
    result_hash: str
    request_preview: Mapping[str, Any]
    result_preview: Mapping[str, Any]
    readback_kind: str
    # A failed or denied receipt names WHY: the domain's own reason code when the
    # exception carries one, else the exception class. Empty on success, and then
    # absent from the payload, so a success receipt's bytes are unchanged.
    failure_reason_code: str = ""

    def to_payload(self) -> dict[str, Any]:
        payload = {
            "receipt_id": self.receipt_id,
            "action_key": self.action_key,
            "action_version": self.action_version,
            "organization_id": self.organization_id,
            "principal_kind": self.principal_kind,
            "principal_subject": self.principal_subject,
            "request_hash": self.request_hash,
            "status": self.status,
            "effect": self.effect,
            "mode": self.mode,
            "write_mode_floor": self.write_mode_floor,
            "provider_keys": list(self.provider_keys),
            "idempotency_key": self.idempotency_key,
            "run_id": self.run_id,
            "step_key": self.step_key,
            "result_hash": self.result_hash,
            "request_preview": dict(self.request_preview),
            "result_preview": dict(self.result_preview),
            "readback_kind": self.readback_kind,
        }
        if self.failure_reason_code:
            payload["failure_reason_code"] = self.failure_reason_code
        return payload


@dataclass(frozen=True, slots=True)
class CapabilityInvocationOutcome:
    result: Mapping[str, Any]
    receipt: CapabilityReceipt
    replayed: bool = False

    def to_payload(self) -> dict[str, Any]:
        return {
            "result": dict(self.result),
            "receipt": self.receipt.to_payload(),
            "replayed": self.replayed,
        }


class CapabilityHandler(Protocol):
    def invoke(
        self,
        context: CapabilityInvocationContext,
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        pass


HandlerIdentity = tuple[str, str, str] | tuple[str, str, str, int]

_HANDLERS: dict[HandlerIdentity, CapabilityHandler] = {}
_DEFAULT_HANDLERS: dict[HandlerIdentity, CapabilityHandler] = {}
_DENIAL_OBSERVERS: dict[str, Callable[..., None]] = {}


def register_capability_invocation_receipt_observer(
    observer: Callable[..., None],
    *,
    dispatch_uid: str,
) -> None:
    """Register a receipt observer through the Command Center service boundary."""

    if not callable(observer) or not str(dispatch_uid or "").strip():
        raise ValueError("receipt observer requires a callable and dispatch_uid")
    post_save.connect(
        observer,
        sender=CapabilityInvocationReceipt,
        dispatch_uid=dispatch_uid,
        weak=False,
    )


def read_succeeded_capability_receipt(
    *,
    organization_id: str,
    receipt_id: str,
    using: str,
) -> dict[str, Any] | None:
    """Return the bounded durable receipt fields used by outcome observers."""

    durable = (
        CapabilityInvocationReceipt.objects.using(using)
        .filter(
            organization_id=organization_id,
            receipt_id=receipt_id,
            status=CapabilityInvocationReceipt.Status.SUCCEEDED,
        )
        .only("created_at", "action_key", "request_hash", "receipt_payload")
        .first()
    )
    if durable is None:
        return None
    return {
        "created_at": durable.created_at.isoformat(),
        "action_key": durable.action_key,
        "request_hash": durable.request_hash,
        "receipt_payload": dict(durable.receipt_payload or {}),
    }


def register_capability_denial_observer(
    module_key: str,
    observer: Callable[..., None],
) -> None:
    """Register a module-owned denial observer without a control-plane reach-in."""

    if not module_key or not callable(observer):
        raise ValueError("denial observer requires a module_key and callable")
    _DENIAL_OBSERVERS[module_key] = observer


def register_capability_handler(
    module_key: str,
    capability_key: str,
    action: str,
    handler: CapabilityHandler,
    *,
    version: int | None = None,
    persistent: bool = False,
) -> None:
    """Register a concrete module-owned capability handler."""

    if version is not None and (type(version) is not int or version < 1):
        raise ValueError("capability handler version must be a positive integer")
    key: HandlerIdentity = (
        (module_key, capability_key, action)
        if version is None
        else (module_key, capability_key, action, version)
    )
    _HANDLERS[key] = handler
    if persistent:
        _DEFAULT_HANDLERS[key] = handler


def clear_capability_handlers_for_tests() -> None:
    _HANDLERS.clear()
    _HANDLERS.update(_DEFAULT_HANDLERS)


def iter_registered_capability_handlers(
    *,
    persistent_only: bool = False,
) -> tuple[tuple[str, str, str], ...]:
    """Return registered capability handler keys for runtime/factory introspection."""

    registry = _DEFAULT_HANDLERS if persistent_only else _HANDLERS
    return tuple(sorted({key[:3] for key in registry}))


def iter_registered_capability_handler_versions(
    *,
    persistent_only: bool = False,
) -> tuple[tuple[str, str, str, int | None], ...]:
    """Return exact version-bound and generic runtime handler identities."""

    registry = _DEFAULT_HANDLERS if persistent_only else _HANDLERS
    return tuple(
        sorted(
            ((*key, None) if len(key) == 3 else key for key in registry),
            key=lambda key: (*key[:3], -1 if key[3] is None else key[3]),
        )
    )


def declared_capability_actions() -> tuple[tuple[str, str, str], ...]:
    """Return all architecture-declared module capability actions."""

    declared: list[tuple[str, str, str]] = []
    for module in get_architecture().modules.values():
        for capability in module.exposed_capabilities:
            for action in capability.actions:
                declared.append((module.key, capability.key, action))
    return tuple(sorted(declared))


def missing_registered_capability_handlers(
    *,
    persistent_only: bool = False,
) -> tuple[tuple[str, str, str], ...]:
    """Return architecture-declared capability actions missing runtime handlers."""

    registered = set(iter_registered_capability_handlers(persistent_only=persistent_only))
    return tuple(key for key in declared_capability_actions() if key not in registered)


def resolve_capability_policy_decision(
    *,
    organization: Any,
    decision_id: str = "",
    run: Any | None = None,
    step: Any | None = None,
    engine_key: str,
    module_key: str,
    capability_key: str,
    action: str,
    decision: str,
    reason_code: str,
    policy_key: str = "",
    policy_category: str = "capacity",
    input_summary: Mapping[str, Any] | None = None,
    output_summary: Mapping[str, Any] | None = None,
    evidence: list[Any] | None = None,
    decided_by: str = "",
) -> PolicyDecision:
    """Resolve or create the policy row that backs a capability-gated decision."""

    existing = get_policy_decision_for_organization(
        organization=organization,
        decision_id=decision_id,
    )
    if existing is not None:
        return existing
    return create_policy_decision(
        organization=organization,
        run=run,
        step=step,
        engine_key=engine_key,
        policy_key=policy_key
        or ("capacity_default" if policy_category == "capacity" else f"{capability_key}_gate"),
        policy_category=policy_category,
        decision=decision,
        reason_code=reason_code,
        input_summary=dict(input_summary or {}),
        output_summary={
            "module_key": module_key,
            "capability_key": capability_key,
            "action": action,
            **dict(output_summary or {}),
        },
        evidence=list(evidence or []),
        decided_by=decided_by or f"capability:{module_key}.{capability_key}.{action}",
    )


def _get_capability(module_key: str, capability_key: str) -> CapabilityContract:
    architecture = get_architecture()
    module = architecture.modules.get(module_key)
    if module is None:
        raise CapabilityInvocationError(f"unknown module {module_key}")
    for capability in module.exposed_capabilities:
        if capability.key == capability_key:
            return capability
    raise CapabilityInvocationError(
        f"module {module_key} does not expose capability {capability_key}"
    )


def resolve_capability_contract(module_key: str, capability_key: str) -> CapabilityContract:
    """Resolve one canonical capability for non-invocation policy adapters."""

    return _get_capability(module_key, capability_key)


def _assert_tenant_scope(
    *,
    organization: Any,
    actor: Any | None,
    engine_run: EngineRun | None,
    engine_step: EngineRunStep | None,
) -> None:
    if engine_run is not None and engine_run.organization_id != organization.id:
        raise CapabilityAccessDenied(
            "engine run does not belong to organization",
            denial_stage="tenant_scope",
            reason_code="run_org_mismatch",
        )
    if engine_run is None and engine_step is not None:
        raise CapabilityAccessDenied(
            "engine step requires an engine run",
            denial_stage="tenant_scope",
            reason_code="step_without_run",
        )
    if engine_step is not None and (
        engine_step.organization_id != organization.id or engine_step.run_id != engine_run.id
    ):
        raise CapabilityAccessDenied(
            "engine step does not belong to organization/run",
            denial_stage="tenant_scope",
            reason_code="step_scope_mismatch",
        )
    profile = getattr(actor, "profile", None)
    if profile is not None and profile.organization_id != organization.id:
        raise CapabilityAccessDenied(
            "actor does not belong to organization",
            denial_stage="tenant_scope",
            reason_code="actor_org_mismatch",
        )


def _permission_key_for(
    *,
    capability: CapabilityContract,
    module_key: str,
    capability_key: str,
    action: str,
) -> str:
    return capability.permission_key_template.format(
        module_key=module_key,
        capability_key=capability_key,
        action=action,
    )


def _permission_aliases(
    *,
    permission_key: str,
    module_key: str,
    capability_key: str,
    action: str,
) -> tuple[str, ...]:
    dotted = (
        permission_key,
        f"{module_key}.{capability_key}",
        capability_key,
        module_key,
    )
    slug_safe = tuple(key.replace(".", "_") for key in dotted)
    return tuple(dict.fromkeys((*slug_safe, *dotted)))


def _system_actor_reason(payload: Mapping[str, Any]) -> str:
    return str(payload.get("system_actor_reason") or "").strip()


def _redact_value(value: Any, *, fields: tuple[str, ...]) -> Any:
    sensitive = {field.lower() for field in fields}
    if isinstance(value, Mapping):
        return {
            str(key): (
                "[REDACTED]"
                if str(key).lower() in sensitive
                else _redact_value(item, fields=fields)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(item, fields=fields) for item in value]
    if isinstance(value, tuple):
        return [_redact_value(item, fields=fields) for item in value]
    return value


def _redacted_mapping(
    value: Mapping[str, Any],
    *,
    fields: tuple[str, ...],
) -> dict[str, Any]:
    return dict(_redact_value(dict(value), fields=fields))


def _safe_receipt_summary(
    value: Mapping[str, Any],
    *,
    schema: Mapping[str, Any],
    redacted_fields: tuple[str, ...],
) -> dict[str, Any]:
    """Summarize typed data without persisting customer/provider content."""

    declared = set((schema.get("properties") or {}).keys())
    blocked = {field.lower() for field in redacted_fields}
    sensitive_tokens = (
        "email",
        "token",
        "password",
        "secret",
        "authorization",
        "raw_",
        "profile",
        "payload",
        "content",
        "subject",
        "recipient",
        "description",
        "notes",
        "settings",
        "custom_vars",
        "company",
        "title",
        "url",
        "name",
    )
    present_fields = sorted(str(key) for key in value if str(key) in declared)
    try:
        summary_hash = hashlib.sha256(canonical_json(dict(value)).encode("utf-8")).hexdigest()
    except (TypeError, ValueError):
        summary_hash = hashlib.sha256(
            canonical_json(
                {
                    "invalid_value_type": type(value).__name__,
                    "declared_field_count": len(present_fields),
                }
            ).encode("utf-8")
        ).hexdigest()
    summary: dict[str, Any] = {
        "fields": present_fields,
        "sha256": summary_hash,
    }
    statuses: dict[str, Any] = {}
    counts: dict[str, Any] = {}
    references: dict[str, Any] = {}
    flags: dict[str, bool] = {}
    safe_labels = {
        "action",
        "capability_action",
        "effect",
        "kind",
        "mode",
        "operation",
        "provider_key",
        "status",
        "type",
        "usage_operation",
    }
    for raw_key, item in value.items():
        key = str(raw_key)
        lowered = key.lower()
        if key not in declared or lowered in blocked:
            continue
        if any(token in lowered for token in sensitive_tokens):
            continue
        if key == "seed_source" and isinstance(item, Mapping) and set(item) == {"upload_id", "row_count", "company_count", "max_contacts_per_company"}:
            try:
                upload_id = str(UUID(str(item["upload_id"])))
            except (ValueError, TypeError, AttributeError):
                continue
            row_count = item["row_count"]
            company_count = item["company_count"]
            max_contacts = item["max_contacts_per_company"]
            if (type(row_count) is int and 1 <= row_count <= 10000 and type(company_count) is int and 1 <= company_count <= 200
                    and type(max_contacts) is int and 1 <= max_contacts <= 10):
                counts["seed_max_contacts_per_company"] = max_contacts
                references["seed_upload_id"] = upload_id
                counts["seed_row_count"] = row_count
                counts["seed_company_count"] = company_count
        elif key in safe_labels and isinstance(item, (str, int, bool)):
            statuses[key] = item
        elif isinstance(item, bool):
            flags[key] = item
        elif "count" in lowered and isinstance(item, int):
            counts[key] = item
        elif "count" in lowered and isinstance(item, Mapping):
            numeric_counts = {
                str(count_key): count_value
                for count_key, count_value in item.items()
                if isinstance(count_value, int) and not isinstance(count_value, bool)
            }
            if numeric_counts:
                counts[key] = numeric_counts
        elif lowered == "id" or lowered.endswith(("_id", "_ref")):
            if isinstance(item, (str, int)):
                references[key] = item
        elif lowered.endswith(("_ids", "_refs")) and isinstance(item, list):
            references[key] = [
                reference for reference in item if isinstance(reference, (str, int))
            ][:100]
    if statuses:
        summary["statuses"] = statuses
    if counts:
        summary["counts"] = counts
    if references:
        summary["references"] = references
    if flags:
        summary["flags"] = flags
    return summary


def _safe_legacy_event_projection(
    value: Mapping[str, Any],
    *,
    schema: Mapping[str, Any],
    redacted_fields: tuple[str, ...],
) -> dict[str, Any]:
    """Preserve the old event readback shape using only summary-safe values."""

    summary = _safe_receipt_summary(
        value,
        schema=schema,
        redacted_fields=redacted_fields,
    )
    projection: dict[str, Any] = {}
    for group in ("statuses", "counts", "references", "flags"):
        grouped = summary.get(group)
        if isinstance(grouped, Mapping):
            projection.update(grouped)

    declared = set((schema.get("properties") or {}).keys())
    blocked = {field.lower() for field in redacted_fields}
    for raw_key, item in value.items():
        key = str(raw_key)
        lowered = key.lower()
        if key not in declared or lowered in blocked:
            continue
        if isinstance(item, int) and not isinstance(item, bool):
            projection.setdefault(key, item)
    return projection


_UNREAD = object()


class _DiscoveryAuthorization:
    """Authorization facts read once for ONE ``discover_capability_actions`` call.

    Inside one walk the organization, the actor and the actor's role do not
    change, so the role, each entitlement key and the role's override rows give
    the same answer for every action. Reading them per action cost three bound
    reads per catalog entry (about 6 s per discovery on staging). This object
    reads each at most once, lazily, and is thrown away when the walk returns:
    it is never cached in the process, across requests, or across tenants.

    Every decision still goes through the same functions as the per-action
    path (``command_center_entitlement_enabled``, ``resolve_actor_platform_role``
    and the one override precedence rule), so the answers are the same. When
    the override rows cannot be read in one go, each action falls back to the
    per-action override read -- never to "no overrides".
    """

    def __init__(self, *, organization: Any, actor: Any | None) -> None:
        self.organization = organization
        self.actor = actor
        self._entitlements: dict[str, bool] = {}
        self._role: Any = _UNREAD

    def entitlement_enabled(self, entitlement_key: str) -> bool:
        if entitlement_key not in self._entitlements:
            self._entitlements[entitlement_key] = command_center_entitlement_enabled(
                self.organization,
                entitlement_key,
            )
        return self._entitlements[entitlement_key]

    def role(self) -> str | None:
        if self._role is _UNREAD:
            self._role = resolve_platform_role(
                actor=self.actor,
                organization=self.organization,
            )
        return self._role


def check_capability_permission(
    *,
    organization: Any,
    actor: Any | None,
    permission_key: str,
    module_key: str,
    capability_key: str,
    action: str,
    allowed_roles: tuple[str, ...] = (),
    discovery_authorization: _DiscoveryAuthorization | None = None,
) -> bool:
    """Decide whether ``actor`` may use one capability action.

    ``discovery_authorization`` is passed only by ``discover_capability_actions``
    so a catalog walk reads the role and the override rows once. It must be
    bound to this same organization and actor; one that is not is ignored and
    the per-action reads run.
    """

    if actor is None:
        return False
    if discovery_authorization is not None and (
        discovery_authorization.organization is not organization
        or discovery_authorization.actor is not actor
    ):
        discovery_authorization = None
    if discovery_authorization is None:
        role = resolve_platform_role(actor=actor, organization=organization)
    else:
        role = discovery_authorization.role()
    if role is None:
        return False

    # NO PER-ROLE FEATURE OVERRIDE LAYER. The source tree let a
    # ``RoleCapabilityOverride`` row widen or narrow one role's access to one
    # capability, and read those rows here. That table belongs to the identity
    # surface and does not exist in this product, so the decision is the plain
    # one: the capability's declared roles, then the module's declared roles,
    # then the administrative roles. Reintroducing the layer means adding the
    # model and its write path first -- not an `if override is not None` here.
    if role in allowed_roles:
        return True
    module_manifest = MODULE_MANIFESTS.get(module_key)
    if module_manifest is not None and role in module_manifest.roles:
        return True
    if role in {"admin", "superadmin"}:
        return True
    return False


def evaluate_capability_capacity(
    *,
    organization: Any,
    actor: Any | None,
    capacity_key: str,
    module_key: str,
    capability_key: str,
    action: str,
    payload: Mapping[str, Any],
    engine_run: EngineRun | None = None,
    engine_step: EngineRunStep | None = None,
) -> bool:
    requested = payload.get("capacity_requested")
    if not isinstance(requested, Mapping):
        return action not in {"write", "apply"}
    if action in {"write", "apply"} and not any(
        _positive_capacity_value(value) for value in requested.values()
    ):
        return False
    requested_engine_key = str(payload.get("engine_key") or "").strip()
    if engine_run is not None:
        engine_key = str(engine_run.engine_key or "").strip()
        if requested_engine_key and requested_engine_key != engine_key:
            raise CapabilityAccessDenied(
                f"capacity engine_key {requested_engine_key!r} does not match "
                f"authenticated run engine {engine_key!r}",
                denial_stage="capacity_engine_scope",
                reason_code="engine_key_mismatch",
            )
    else:
        engine_key = requested_engine_key or "outbound_pipeline"
    budget_key = str(payload.get("budget_key") or "default")
    decision = evaluate_capacity_request(
        organization=organization,
        engine_key=engine_key,
        budget_key=budget_key,
        run=engine_run,
        step=engine_step,
        requested=requested,
        decided_by=f"capability:{module_key}.{capability_key}.{action}",
    )
    if isinstance(payload, dict):
        payload["_capability_capacity_decision_id"] = str(decision.id)
        payload["_capability_capacity_decision"] = decision.decision
        payload["_capability_capacity_reason_code"] = decision.reason_code
    return decision.decision == PolicyDecision.Decision.ALLOW


def _positive_capacity_value(value: Any) -> bool:
    try:
        return int(value) > 0
    except (TypeError, ValueError):
        return False


def _requested_quota_quantity(
    *,
    payload: Mapping[str, Any],
    meter_key: str,
) -> int | None:
    raw = payload.get("quota_requested")
    if raw is None:
        raw = payload.get("usage_requested")
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        raw = raw.get(meter_key, raw.get("quantity"))
    try:
        quantity = int(raw)
    except (TypeError, ValueError) as exc:
        raise CapabilityInvocationError("quota_requested must be a positive integer") from exc
    if quantity <= 0:
        raise CapabilityInvocationError("quota_requested must be a positive integer")
    return quantity


def enforce_capability_quota(
    *,
    organization: Any,
    meter_key: str,
    module_key: str,
    capability_key: str,
    action: str,
    payload: Mapping[str, Any],
) -> int | None:
    if action not in {"write", "apply"}:
        return None
    quantity = _requested_quota_quantity(payload=payload, meter_key=meter_key)
    if quantity is None:
        raise CapabilityAccessDenied(
            f"quota request required for {module_key}.{capability_key}:{action}"
        )
    remaining = command_center_quota_remaining(organization, meter_key)
    if remaining is not None and quantity > remaining:
        raise CapabilityAccessDenied(
            f"quota exceeded for {meter_key}: requested {quantity}, remaining {remaining}"
        )
    return quantity


def record_capability_usage(
    *,
    organization: Any,
    meter_key: str,
    quantity: int | None,
    module_key: str,
    capability_key: str,
    action: str,
    actor: Any | None,
    engine_key: str,
    operation: str,
    idempotency_key: str,
    system_actor_reason: str,
) -> None:
    if quantity is None:
        return
    try:
        record_command_center_usage(
            UsageContext(
                organization=organization,
                actor_id=str(getattr(actor, "pk", "") or ""),
                system_actor_reason=system_actor_reason if actor is None else "",
                module_key=module_key,
                engine_key=engine_key,
                capability_key=capability_key,
                operation=operation,
                idempotency_key=idempotency_key,
            ),
            meter_key,
            quantity=0,
            metadata={
                "source": "capability_door",
                "module_key": module_key,
                "capability_key": capability_key,
                "action": action,
                "requested_quantity": quantity,
            },
            outcome="planned",
            enforce_quota=False,
        )
    except PermissionError as exc:
        raise CapabilityAccessDenied(str(exc)) from exc


def record_capability_access(
    *,
    organization: Any,
    actor: Any | None,
    module_key: str,
    capability_key: str,
    action: str,
    permission_key: str,
    allowed: bool,
    engine_run: EngineRun | None = None,
    engine_step: EngineRunStep | None = None,
    access_audit_event_type: str = "capability_access",
    denial_stage: str = "",
    denial_reason: str = "",
    denial_reason_code: str = "",
    system_actor_reason: str = "",
    policy_decision_id: str = "",
    capacity_decision: str = "",
    capacity_reason_code: str = "",
    quota_meter_key: str = "",
    quota_quantity: int | None = None,
    plan_diagnostic: Mapping[str, Any] | None = None,
) -> None:
    audit_payload = {
        "source": "capability_door",
        "module_key": module_key,
        "capability_key": capability_key,
        "action": action,
        "permission_key": permission_key,
        "allowed": allowed,
        "actor_id": str(getattr(actor, "id", "") or ""),
        "actor_kind": "system" if actor is None else "user",
    }
    # A handler that reaches a decision worth explaining stores its own cause on
    # the same audited row as the decision, so a zero-yield outcome is read from
    # a record instead of inferred from an absence.
    if plan_diagnostic:
        audit_payload["plan_diagnostic"] = dict(plan_diagnostic)
    if actor is None and system_actor_reason:
        audit_payload["system_actor_reason"] = system_actor_reason
    if policy_decision_id:
        audit_payload["policy_decision_id"] = policy_decision_id
    if capacity_decision:
        audit_payload["capacity_decision"] = capacity_decision
    if capacity_reason_code:
        audit_payload["capacity_reason_code"] = capacity_reason_code
    if quota_meter_key:
        audit_payload["quota_meter_key"] = quota_meter_key
    if quota_quantity is not None:
        audit_payload["quota_quantity"] = quota_quantity
    if not allowed:
        audit_payload["denial_stage"] = denial_stage or "permission"
        audit_payload["denial_reason"] = denial_reason or "access denied"
        if denial_reason_code:
            audit_payload["denial_reason_code"] = denial_reason_code
    if engine_run is None:
        create_configuration_audit_event(
            organization=organization,
            resource_type=ConfigurationAuditEvent.ResourceType.CAPABILITY_ACCESS,
            resource_id=permission_key[:80],
            action=ConfigurationAuditEvent.Action.UPDATED,
            surface_key="capability_door",
            action_key=f"{module_key}.{capability_key}:{action}",
            engine_key="",
            module_key=module_key,
            provider_key="",
            target_key="",
            actor=actor,
            payload_preview=audit_payload,
        )
        return
    create_engine_event(
        run=engine_run,
        step=engine_step,
        event_type=access_audit_event_type or "capability_access",
        severity=EngineEvent.Severity.INFO if allowed else EngineEvent.Severity.WARNING,
        message=f"Capability access {'allowed' if allowed else 'denied'}: {permission_key}",
        payload=audit_payload,
    )


def _dispatcher_owned_denial_audit(**_audit_fields: Any) -> None:
    """Write nothing: ``_persist_capability_failure`` writes this denial audit.

    ``_execute_capability`` uses this in place of ``record_capability_access``
    for a refusal or failure on a SEGMENTED door only. See the note where
    ``_execute_capability`` selects its denial recorder.
    """


def _tenant_scope_audit_run(
    *,
    organization: Any,
    engine_run: EngineRun | None,
) -> EngineRun | None:
    if engine_run is not None and engine_run.organization_id == organization.id:
        return engine_run
    return None


def _tenant_scope_audit_step(
    *,
    organization: Any,
    engine_run: EngineRun | None,
    engine_step: EngineRunStep | None,
) -> EngineRunStep | None:
    if (
        engine_run is not None
        and engine_step is not None
        and engine_run.organization_id == organization.id
        and engine_step.organization_id == organization.id
        and engine_step.run_id == engine_run.id
    ):
        return engine_step
    return None


def _execute_capability(
    *,
    module_key: str,
    capability_key: str,
    action: str,
    organization: Any,
    actor: Any | None = None,
    engine_run: EngineRun | None = None,
    payload: Mapping[str, Any] | None = None,
    engine_step: EngineRunStep | None = None,
    emit_audit: bool = True,
    action_spec: CapabilityActionSpec,
    trusted_system_grant: str = "",
    authority_ref: Any | None = None,
    bound_effect_authority: Any | None = None,
) -> Mapping[str, Any]:
    """Internal execution stack. Public callers enter through ``capability_invoke``."""

    capability = _get_capability(module_key, capability_key)
    if action not in capability.actions:
        raise CapabilityInvocationError(
            f"capability {module_key}.{capability_key} does not allow action {action}"
        )
    audit_required = action in {"write", "apply"}
    emit_success_audit = bool(emit_audit or audit_required)

    # The canonical door owns this mutable request envelope. Reusing the dict
    # passed by ``capability_invoke`` lets preflight metadata survive a rolled
    # back invocation so the durable failure receipt can relink the exact
    # policy decision outside the failed transaction.
    invocation_payload = payload if isinstance(payload, dict) else dict(payload or {})
    permission_key = _permission_key_for(
        capability=capability,
        module_key=module_key,
        capability_key=capability_key,
        action=action,
    )

    # WHETHER THE TENANT-SCOPE READ BELOW OWNS A BINDING IS DECIDED BY THE
    # HANDLER'S SEGMENTATION, so the handler is resolved here, ahead of that
    # read. The "no handler registered" denial stays where it was, below, and
    # keeps its own denial stage and ordering. A SEGMENTED caller has already
    # committed and closed the transaction that carried its ``app.org_id`` bind,
    # so ``actor.profile`` below would otherwise read unbound: the reverse
    # one-to-one descriptor raises ``RelatedObjectDoesNotExist`` (an
    # ``AttributeError``), ``getattr`` swallows it, and the actor-org check is
    # SKIPPED rather than failing -- the silent-degradation class this campaign
    # exists to close. A NON-segmented caller still holds its bound atomic, so it
    # takes the ``nullcontext`` leg and this read is unchanged for it.
    handler = _HANDLERS.get((module_key, capability_key, action, action_spec.version))
    if handler is None:
        handler = _HANDLERS.get((module_key, capability_key, action))
    segmented_transactions = bool(
        getattr(handler, "segmented_capability_transactions", False)
    )
    # ONE REFUSAL, ONE DENIAL AUDIT. ``capability_invoke`` routes every raise
    # from this function to ``_persist_capability_failure``, which writes the
    # denial audit an auditor reads. A NON-segmented door runs this function
    # inside the dispatcher's atomic, so each denial audit below rolls back with
    # the raise; that branch keeps ``record_capability_access`` unchanged. A
    # SEGMENTED door has already committed and closed that atomic, so the same
    # write would commit and one refusal would read as two audit rows, or as two
    # ``capability_access`` warning events in a run. The failure path owns it.
    record_denial = (
        _dispatcher_owned_denial_audit if segmented_transactions else record_capability_access
    )

    try:
        scope_guard = (
            bound_organization_leg(organization) if segmented_transactions else nullcontext()
        )
        with scope_guard:
            _assert_tenant_scope(
                organization=organization,
                actor=actor,
                engine_run=engine_run,
                engine_step=engine_step,
            )
    except CapabilityAccessDenied as exc:
        audit_engine_run = _tenant_scope_audit_run(
            organization=organization,
            engine_run=engine_run,
        )
        record_denial(
            organization=organization,
            actor=actor,
            module_key=module_key,
            capability_key=capability_key,
            action=action,
            permission_key=permission_key,
            allowed=False,
            engine_run=audit_engine_run,
            engine_step=_tenant_scope_audit_step(
                organization=organization,
                engine_run=audit_engine_run,
                engine_step=engine_step,
            ),
            access_audit_event_type=capability.access_audit_event_type,
            denial_stage="tenant_scope",
            denial_reason=str(exc),
            system_actor_reason=_system_actor_reason(invocation_payload),
        )
        raise
    if actor is None and not trusted_system_grant:
        reason = f"trusted system principal required for {module_key}.{capability_key}:{action}"
        record_denial(
            organization=organization,
            actor=actor,
            module_key=module_key,
            capability_key=capability_key,
            action=action,
            permission_key=permission_key,
            allowed=False,
            engine_run=engine_run,
            engine_step=engine_step,
            access_audit_event_type=capability.access_audit_event_type,
            denial_stage="system_actor",
            denial_reason=reason,
        )
        raise CapabilityAccessDenied(
            reason,
            denial_stage="capacity_operation",
            reason_code="operation_not_declared",
        )

    feature_gate_action = "read" if action == "read" else "write"
    requires_engine = action in capability.engine_required_actions
    feature_gate_engine_key = (
        str(getattr(engine_run, "engine_key", "") or "")
        if requires_engine and engine_run is not None
        else ""
    )
    feature_gate_decision = resolve_feature_gate(
        organization=organization,
        actor=actor,
        module_key=module_key,
        engine_key=feature_gate_engine_key,
        action=feature_gate_action,
        require_engine_context=requires_engine,
    )
    if not feature_gate_decision.allowed:
        reason = f"{feature_gate_decision.reason_code}: {feature_gate_decision.detail}"
        record_denial(
            organization=organization,
            actor=actor,
            module_key=module_key,
            capability_key=capability_key,
            action=action,
            permission_key=permission_key,
            allowed=False,
            engine_run=engine_run,
            engine_step=engine_step,
            access_audit_event_type=capability.access_audit_event_type,
            denial_stage="feature_gate",
            denial_reason=reason,
            denial_reason_code=feature_gate_decision.reason_code,
            system_actor_reason=_system_actor_reason(invocation_payload),
        )
        raise CapabilityAccessDenied(
            reason,
            denial_stage="feature_gate",
            reason_code=feature_gate_decision.reason_code,
        )

    if capability.entitlement_key and not command_center_entitlement_enabled(
        organization, capability.entitlement_key
    ):
        record_denial(
            organization=organization,
            actor=actor,
            module_key=module_key,
            capability_key=capability_key,
            action=action,
            permission_key=permission_key,
            allowed=False,
            engine_run=engine_run,
            engine_step=engine_step,
            access_audit_event_type=capability.access_audit_event_type,
            denial_stage="entitlement",
            denial_reason=f"organization is not entitled to {capability.entitlement_key}",
            system_actor_reason=_system_actor_reason(invocation_payload),
        )
        raise CapabilityAccessDenied(
            f"organization is not entitled to {capability.entitlement_key}",
            denial_stage="entitlement",
            reason_code="capability_entitlement_denied",
        )

    permission_allowed = (
        bool(trusted_system_grant)
        if actor is None
        else check_capability_permission(
            organization=organization,
            actor=actor,
            permission_key=permission_key,
            module_key=module_key,
            capability_key=capability_key,
            action=action,
            allowed_roles=capability.allowed_roles,
        )
    )
    if not permission_allowed:
        record_denial(
            organization=organization,
            actor=actor,
            module_key=module_key,
            capability_key=capability_key,
            action=action,
            permission_key=permission_key,
            allowed=permission_allowed,
            engine_run=engine_run,
            engine_step=engine_step,
            access_audit_event_type=capability.access_audit_event_type,
            denial_stage="rbac" if not permission_allowed else "",
            denial_reason=(
                f"actor is not allowed to {permission_key}" if not permission_allowed else ""
            ),
            system_actor_reason=_system_actor_reason(invocation_payload),
        )
        raise CapabilityAccessDenied(
            f"actor is not allowed to {permission_key}",
            denial_stage="rbac",
            reason_code="capability_rbac_denied",
        )

    normalized_operation = str(invocation_payload.get("operation") or "").strip()
    declared_request_fields = set((action_spec.request_schema.get("properties") or {}).keys())
    operation_contract_applies = bool(
        "operation" in declared_request_fields
        and (capability.capacity_operations or capability.capacity_exempt_operations)
    )
    if (
        action in {"write", "apply"}
        and operation_contract_applies
        and normalized_operation not in capability.capacity_operations
        and normalized_operation not in capability.capacity_exempt_operations
    ):
        reason = (
            f"operation {normalized_operation or '<missing>'} is not declared for "
            f"{module_key}.{capability_key}:{action} capacity enforcement"
        )
        record_denial(
            organization=organization,
            actor=actor,
            module_key=module_key,
            capability_key=capability_key,
            action=action,
            permission_key=permission_key,
            allowed=False,
            engine_run=engine_run,
            engine_step=engine_step,
            access_audit_event_type=capability.access_audit_event_type,
            denial_stage="capacity_operation",
            denial_reason=reason,
            system_actor_reason=_system_actor_reason(invocation_payload),
        )
        raise CapabilityAccessDenied(reason)

    capacity_applies = (
        bool(capability.capacity_key)
        and "capacity_requested" in declared_request_fields
        and (
            not (capability.capacity_operations or capability.capacity_exempt_operations)
            or "operation" in declared_request_fields
        )
        and normalized_operation not in capability.capacity_exempt_operations
        and (
            not capability.capacity_operations
            or normalized_operation in capability.capacity_operations
        )
    )
    if capacity_applies and not evaluate_capability_capacity(
        organization=organization,
        actor=actor,
        capacity_key=capability.capacity_key,
        module_key=module_key,
        capability_key=capability_key,
        action=action,
        payload=invocation_payload,
        engine_run=engine_run,
        engine_step=engine_step,
    ):
        reason = f"capacity policy denied {module_key}.{capability_key}:{action}"
        capacity_decision_id = str(invocation_payload.get("_capability_capacity_decision_id") or "")
        capacity_decision = str(invocation_payload.get("_capability_capacity_decision") or "")
        capacity_reason_code = str(invocation_payload.get("_capability_capacity_reason_code") or "")
        record_denial(
            organization=organization,
            actor=actor,
            module_key=module_key,
            capability_key=capability_key,
            action=action,
            permission_key=permission_key,
            allowed=False,
            engine_run=engine_run,
            engine_step=engine_step,
            access_audit_event_type=capability.access_audit_event_type,
            denial_stage="capacity",
            denial_reason=reason,
            system_actor_reason=_system_actor_reason(invocation_payload),
            policy_decision_id=capacity_decision_id,
            capacity_decision=capacity_decision,
            capacity_reason_code=capacity_reason_code,
        )
        raise CapabilityAccessDenied(reason, policy_decision_id=capacity_decision_id)

    quota_quantity = None
    if capability.quota_meter_key:
        try:
            requested_quota_quantity = _requested_quota_quantity(
                payload=invocation_payload,
                meter_key=capability.quota_meter_key,
            )
        except CapabilityInvocationError:
            requested_quota_quantity = None
        if isinstance(invocation_payload, dict):
            invocation_payload["_capability_quota_quantity"] = requested_quota_quantity
        try:
            quota_quantity = enforce_capability_quota(
                organization=organization,
                meter_key=capability.quota_meter_key,
                module_key=module_key,
                capability_key=capability_key,
                action=action,
                payload=invocation_payload,
            )
        except (CapabilityAccessDenied, CapabilityInvocationError) as exc:
            record_denial(
                organization=organization,
                actor=actor,
                module_key=module_key,
                capability_key=capability_key,
                action=action,
                permission_key=permission_key,
                allowed=False,
                engine_run=engine_run,
                engine_step=engine_step,
                access_audit_event_type=capability.access_audit_event_type,
                denial_stage="quota",
                denial_reason=str(exc),
                system_actor_reason=_system_actor_reason(invocation_payload),
                quota_meter_key=capability.quota_meter_key,
            )
            raise

    if handler is None:
        reason = f"no handler registered for {module_key}.{capability_key}:{action}"
        record_denial(
            organization=organization,
            actor=actor,
            module_key=module_key,
            capability_key=capability_key,
            action=action,
            permission_key=permission_key,
            allowed=False,
            engine_run=engine_run,
            engine_step=engine_step,
            access_audit_event_type=capability.access_audit_event_type,
            denial_stage="handler",
            denial_reason=reason,
            system_actor_reason=_system_actor_reason(invocation_payload),
        )
        error = CapabilityInvocationError(reason)
        error.denial_stage = "handler"
        raise error

    context = CapabilityInvocationContext(
        organization=organization,
        actor=actor,
        engine_run=engine_run,
        engine_step=engine_step,
        capability=capability,
        module_key=module_key,
        action=action,
        action_version=action_spec.version,
        authority_ref=authority_ref,
        _bound_effect_authority=bound_effect_authority,
    )
    using = current_tenant_db_alias()
    try:
        with ExitStack() as transaction_stack:
            if not segmented_transactions:
                transaction_stack.enter_context(transaction.atomic(using=using))
                # The dispatcher seam owns this atomic, so the bind makes the
                # tenant guarantee the CALLEE's own rather than the caller's: a
                # future caller needs no discipline, and the handler's writes run
                # under a bound ``app.org_id`` on the alias resolved above. This
                # covers the NON-segmented branch only. The segmented branch's
                # tail atomic below needs no bind of its own: every write of
                # that tail reaches a leaf helper that binds itself, which the
                # tripwire measures in
                # ``command_center/tests/test_capability_invoke_segmented_bind.py``.
                bind_organization_in_current_transaction(organization, using=using)
            result = dict(handler.invoke(context, invocation_payload))
            if segmented_transactions:
                transaction_stack.enter_context(transaction.atomic(using=using))
            if quota_quantity is not None:
                usage_idempotency_key = str(
                    invocation_payload.get("idempotency_key")
                    or invocation_payload.get("metric_id")
                    or (
                        f"{normalized_operation}:{invocation_payload.get('mode') or 'default'}:"
                        f"{invocation_payload.get('proposal_id')}"
                        if normalized_operation and invocation_payload.get("proposal_id")
                        else ""
                    )
                    or invocation_payload.get("_capability_capacity_decision_id")
                    or ""
                ).strip()
                if not usage_idempotency_key:
                    raise CapabilityInvocationError(
                        f"idempotency key required for metered {module_key}.{capability_key}:{action}"
                    )
                record_capability_usage(
                    organization=organization,
                    meter_key=capability.quota_meter_key,
                    quantity=quota_quantity,
                    module_key=module_key,
                    capability_key=capability_key,
                    action=action,
                    actor=actor,
                    engine_key=str(
                        getattr(engine_run, "engine_key", "")
                        or invocation_payload.get("engine_key")
                        or ""
                    ),
                    operation=normalized_operation or action,
                    idempotency_key=f"capability-plan:{usage_idempotency_key}",
                    system_actor_reason=_system_actor_reason(invocation_payload),
                )
            if invocation_payload.get("_capability_capacity_decision_id"):
                result.setdefault(
                    "capacity_decision_id",
                    str(invocation_payload.get("_capability_capacity_decision_id") or ""),
                )
                result.setdefault(
                    "capacity_decision",
                    str(invocation_payload.get("_capability_capacity_decision") or ""),
                )
                result.setdefault(
                    "capacity_reason_code",
                    str(invocation_payload.get("_capability_capacity_reason_code") or ""),
                )
            try:
                validate_json_schema_instance(result, action_spec.result_schema)
            except CapabilitySchemaError as exc:
                raise CapabilityInvocationError(
                    f"result schema violation for {action_spec.key} v{action_spec.version}: {exc}"
                ) from exc
            emit_enforcement_audit = bool(
                invocation_payload.get("_capability_capacity_decision_id")
                or quota_quantity is not None
            )
            if emit_success_audit or emit_enforcement_audit:
                quota_quantity_value: int | None
                try:
                    quota_quantity_value = (
                        int(quota_quantity) if quota_quantity is not None else None
                    )
                except (TypeError, ValueError):
                    quota_quantity_value = None
                record_capability_access(
                    organization=organization,
                    actor=actor,
                    module_key=module_key,
                    capability_key=capability_key,
                    action=action,
                    permission_key=permission_key,
                    allowed=True,
                    engine_run=engine_run,
                    engine_step=engine_step,
                    access_audit_event_type=capability.access_audit_event_type,
                    system_actor_reason=_system_actor_reason(invocation_payload),
                    policy_decision_id=str(
                        invocation_payload.get("_capability_capacity_decision_id") or ""
                    ),
                    capacity_decision=str(
                        invocation_payload.get("_capability_capacity_decision") or ""
                    ),
                    capacity_reason_code=str(
                        invocation_payload.get("_capability_capacity_reason_code") or ""
                    ),
                    quota_meter_key=capability.quota_meter_key,
                    quota_quantity=quota_quantity_value,
                )
            if emit_success_audit and engine_run is not None and capability.audit_event_type:
                create_engine_event(
                    run=engine_run,
                    step=engine_step,
                    event_type=capability.audit_event_type,
                    severity=EngineEvent.Severity.INFO,
                    message=f"Invoked {module_key}.{capability_key}:{action}",
                    payload={
                        "module_key": module_key,
                        "capability_key": capability_key,
                        "action": action,
                        "request_summary": _safe_receipt_summary(
                            invocation_payload,
                            schema=action_spec.request_schema,
                            redacted_fields=action_spec.redaction.request_fields,
                        ),
                        "result_summary": _safe_receipt_summary(
                            result,
                            schema=action_spec.result_schema,
                            redacted_fields=action_spec.redaction.result_fields,
                        ),
                        "result": _safe_legacy_event_projection(
                            result,
                            schema=action_spec.result_schema,
                            redacted_fields=action_spec.redaction.result_fields,
                        ),
                    },
                )
    except CapabilityAccessDenied as exc:
        denial_stage = str(getattr(exc, "denial_stage", "") or "quota")
        record_denial(
            organization=organization,
            actor=actor,
            module_key=module_key,
            capability_key=capability_key,
            action=action,
            permission_key=permission_key,
            allowed=False,
            engine_run=engine_run,
            engine_step=engine_step,
            access_audit_event_type=capability.access_audit_event_type,
            denial_stage=denial_stage,
            denial_reason=str(exc),
            system_actor_reason=_system_actor_reason(invocation_payload),
            policy_decision_id=str(
                invocation_payload.get("_capability_capacity_decision_id") or ""
            ),
            capacity_decision=str(invocation_payload.get("_capability_capacity_decision") or ""),
            capacity_reason_code=str(
                invocation_payload.get("_capability_capacity_reason_code") or ""
            ),
            quota_meter_key=capability.quota_meter_key,
            quota_quantity=quota_quantity,
        )
        raise
    except Exception as exc:
        denial_stage = _failure_denial_stage(exc)
        record_denial(
            organization=organization,
            actor=actor,
            module_key=module_key,
            capability_key=capability_key,
            action=action,
            permission_key=permission_key,
            allowed=False,
            engine_run=engine_run,
            engine_step=engine_step,
            access_audit_event_type=capability.access_audit_event_type,
            denial_stage=denial_stage,
            denial_reason=str(exc),
            system_actor_reason=_system_actor_reason(invocation_payload),
            policy_decision_id=str(
                invocation_payload.get("_capability_capacity_decision_id") or ""
            ),
            capacity_decision=str(invocation_payload.get("_capability_capacity_decision") or ""),
            capacity_reason_code=str(
                invocation_payload.get("_capability_capacity_reason_code") or ""
            ),
            quota_meter_key=capability.quota_meter_key,
            quota_quantity=quota_quantity,
        )
        raise
    return result


def _resolve_call_context(
    context: CallContext,
    spec: CapabilityActionSpec | None = None,
) -> tuple[Any, Any | None, str]:
    if not isinstance(context, CallContext):
        raise CapabilityAccessDenied(
            "trusted CallContext is required",
            denial_stage="call_context",
            reason_code="call_context_missing",
        )
    organization = find_command_center_organization_by_id(str(context.org_id))
    if organization is None:
        raise CapabilityAccessDenied(
            "CallContext organization does not exist",
            denial_stage="call_context",
            reason_code="organization_unknown",
        )

    if isinstance(context.principal, UserPrincipal):
        actor = find_command_center_user_by_id(context.principal.subject)
        if actor is None:
            raise CapabilityAccessDenied(
                "CallContext user principal does not resolve",
                denial_stage="call_context",
                reason_code="principal_unknown",
            )
        return organization, actor, ""

    if isinstance(context.principal, SystemPrincipal):
        if spec is not None and context.principal.grant not in spec.system_grants:
            raise CapabilityAccessDenied(
                f"system grant {context.principal.grant!r} is not allowed for {spec.key}",
                denial_stage="system_principal",
                reason_code="system_grant_denied",
            )
        return organization, None, context.principal.grant

    raise CapabilityAccessDenied(
        "CallContext principal is not supported",
        denial_stage="call_context",
        reason_code="principal_invalid",
    )


def _enforce_write_mode_floor(
    *,
    spec: CapabilityActionSpec,
    run: EngineRun | None,
) -> None:
    if spec.effect == "read":
        return
    if run is None:
        if spec.effect == "local_write":
            return
        raise CapabilityInvocationError(f"run is required for {spec.effect} action {spec.key}")
    levels = {
        "read_only": 0,
        "dry_run": 1,
        "contract_gated": 2,
        "live": 3,
    }
    actual = str(run.safety_mode or "read_only")
    if levels.get(actual, -1) < levels[spec.write_mode_floor]:
        raise CapabilityAccessDenied(
            f"run safety mode {actual!r} is below {spec.write_mode_floor!r} for {spec.key}",
            denial_stage="write_mode_floor",
            reason_code="write_mode_floor_denied",
        )


def _capability_request_hash(
    *,
    context: CallContext,
    spec: CapabilityActionSpec,
    request: Mapping[str, Any],
) -> str:
    return canonical_request_hash(
        {
            "org_id": str(context.org_id),
            "action_key": spec.key,
            "action_version": spec.version,
            "request": dict(request),
        }
    )


def _principal_receipt_fields(context: CallContext) -> tuple[str, str]:
    if isinstance(context.principal, UserPrincipal):
        return (
            "user",
            "sha256:" + hashlib.sha256(context.principal.subject.encode("utf-8")).hexdigest(),
        )
    system_identity = f"{context.principal.name}:{context.principal.grant}"
    return "system", "sha256:" + hashlib.sha256(system_identity.encode("utf-8")).hexdigest()


def _replay_principal_matches(
    *,
    receipt_row: Any,
    principal_kind: str,
    principal_subject: str,
) -> bool:
    """Return whether the caller IS the principal the receipt was recorded for.

    An idempotency key is bound to the principal that created it. Without this
    check the door answered a SUCCEEDED replay out of the stored payload before
    any current-actor authorization ran, so actor B inside the same tenant could
    present actor A's key and request and receive A's result. Accepts either a
    ``CapabilityInvocationReceipt`` row or a ``CapabilityReceipt`` payload, both
    of which carry the principal columns the door records on every invocation.
    """

    return (
        str(getattr(receipt_row, "principal_kind", "")) == principal_kind
        and str(getattr(receipt_row, "principal_subject", "")) == principal_subject
    )


def _recorded_replay_authority(*, authority_row: Any) -> Any | None:
    """Return the ``AuthorityRef`` the STORED result was actually authorized by.

    Re-reading only the authority the caller PRESENTS is not enough: a caller
    that executed under a mandate could replay with no ``authority_ref`` at all
    and skip the mandate check entirely. The receipt already records the
    approving episode and the mandate version it ran under, so the replay
    re-checks what actually authorized the effect, and a presentation that
    disagrees with the record is refused rather than trusted.
    """

    if authority_row is None:
        return None
    from task_outbox.contracts import AuthorityRef

    episode_id = getattr(authority_row, "approval_episode_id", None)
    if episode_id:
        episode = getattr(authority_row, "approval_episode", None)
        episode_version = getattr(episode, "version", None)
        if episode_version is not None:
            return AuthorityRef(
                kind="approval_episode",
                authority_id=str(episode_id),
                authority_version=int(episode_version),
            )
    mandate_version = getattr(authority_row, "mandate_version", None)
    if mandate_version is not None:
        return AuthorityRef(
            kind="pilot_mandate",
            authority_id=str(mandate_version.mandate_id),
            authority_version=int(mandate_version.version),
        )
    return None


def _authorize_current_capability(
    *,
    spec: CapabilityActionSpec,
    organization: Any,
    actor: Any | None,
    system_grant: str,
    engine_run: EngineRun | None,
    engine_step: EngineRunStep | None,
    entitlement_reader: Callable[[Any, str], bool] | None = None,
) -> None:
    """The shared current-authority gates, without execution or consumption."""
    entitlement_reader = entitlement_reader or command_center_entitlement_enabled
    capability = _get_capability(spec.module_key, spec.capability_key)
    _assert_tenant_scope(
        organization=organization,
        actor=actor,
        engine_run=engine_run,
        engine_step=engine_step,
    )
    if actor is None and not system_grant:
        raise CapabilityAccessDenied(
            f"trusted system principal required for "
            f"{spec.module_key}.{spec.capability_key}:{spec.action}",
            denial_stage="system_actor",
            reason_code="operation_not_declared",
        )
    feature_gate_action = "read" if spec.action == "read" else "write"
    requires_engine = spec.action in capability.engine_required_actions
    feature_gate_engine_key = (
        str(getattr(engine_run, "engine_key", "") or "")
        if requires_engine and engine_run is not None
        else ""
    )
    feature_gate_decision = resolve_feature_gate(
        organization=organization,
        actor=actor,
        module_key=spec.module_key,
        engine_key=feature_gate_engine_key,
        action=feature_gate_action,
        require_engine_context=requires_engine,
    )
    if not feature_gate_decision.allowed:
        raise CapabilityAccessDenied(
            f"{feature_gate_decision.reason_code}: {feature_gate_decision.detail}",
            denial_stage="feature_gate",
            reason_code=feature_gate_decision.reason_code,
        )
    if capability.entitlement_key and not entitlement_reader(
        organization, capability.entitlement_key
    ):
        raise CapabilityAccessDenied(
            f"organization is not entitled to {capability.entitlement_key}",
            denial_stage="entitlement",
            reason_code="capability_entitlement_denied",
        )
    permission_key = _permission_key_for(
        capability=capability,
        module_key=spec.module_key,
        capability_key=spec.capability_key,
        action=spec.action,
    )
    permission_allowed = (
        bool(system_grant)
        if actor is None
        else check_capability_permission(
            organization=organization,
            actor=actor,
            permission_key=permission_key,
            module_key=spec.module_key,
            capability_key=spec.capability_key,
            action=spec.action,
            allowed_roles=capability.allowed_roles,
        )
    )
    if not permission_allowed:
        raise CapabilityAccessDenied(
            f"actor is not allowed to {permission_key}",
            denial_stage="rbac",
            reason_code="capability_rbac_denied",
        )


def _reassert_replay_authority(
    *,
    context: CallContext,
    spec: CapabilityActionSpec,
    organization: Any,
    actor: Any | None,
    system_grant: str,
    engine_run: EngineRun | None,
    engine_step: EngineRunStep | None,
    request_hash: str,
    authority_row: Any | None = None,
    pending_approval: bool = False,
) -> None:
    """Re-read the caller's CURRENT authority before serving a stored result.

    A replay must never be a cached authorization decision. The stored receipt
    proves what was allowed once; it says nothing about the grants, entitlement,
    feature gate or mandate the caller holds now. Because the effect has already
    been applied exactly once, this leg is strictly READ-ONLY: it repeats the
    door's authorization gates and none of its consumption steps (capacity,
    quota, usage, handler), so a re-read can only refuse a replay -- it can never
    re-execute the effect or charge for it twice.

    Denials raise the same exception types the live path raises, so the outer
    failure path records one denial audit and cannot clobber the SUCCEEDED row.
    """

    _authorize_current_capability(
        spec=spec,
        organization=organization,
        actor=actor,
        system_grant=system_grant,
        engine_run=engine_run,
        engine_step=engine_step,
    )

    current_ref = getattr(context, "authority_ref", None)
    recorded_ref = _recorded_replay_authority(authority_row=authority_row)
    if pending_approval:
        # A PROPOSAL REPLAY IS NOT AN EXECUTION REPLAY. The episode is pending by
        # design, so its executable status says nothing here and the caller that
        # proposed it still presents the ORIGINAL authority, not the episode that
        # did not exist yet. What must still hold is the mandate behind it: a
        # revoked or expired mandate refuses the pending payload too.
        from command_center.agentic_policy import _load_mandate_authority

        episode = getattr(authority_row, "approval_episode", None)
        mandate_version = getattr(episode, "mandate_version", None) or getattr(
            authority_row, "mandate_version", None
        )
        if mandate_version is not None:
            from task_outbox.contracts import AuthorityRef

            mandate_ref: Any = AuthorityRef(
                kind="pilot_mandate",
                authority_id=str(mandate_version.mandate_id),
                authority_version=int(mandate_version.version),
            )
        elif current_ref is not None and current_ref.kind == "pilot_mandate":
            mandate_ref = current_ref
        else:
            # An approved-episode presentation has already been re-read by the
            # approval path; anything else has no mandate to re-check here.
            return
        _load_mandate_authority(
            context=context,
            authority_ref=mandate_ref,
            spec=spec,
            request_hash=request_hash,
            allow_checkpoint=True,
        )
        return
    if recorded_ref is not None and current_ref is not None:
        # ``AuthorityRef`` coerces its own fields on construction (``authority_id``
        # comes back as a ``UUID``), so BOTH sides are stringified here. Comparing
        # one string to one UUID refused every legitimate mandate replay.
        same_authority = (
            str(getattr(current_ref, "kind", "")) == str(recorded_ref.kind)
            and str(getattr(current_ref, "authority_id", "")) == str(recorded_ref.authority_id)
            and int(getattr(current_ref, "authority_version", 0) or 0)
            == int(recorded_ref.authority_version)
        )
        if not same_authority:
            from command_center.agentic_policy import AgenticPolicyDenied

            raise AgenticPolicyDenied(
                "replay authority does not match the recorded authority",
                reason_code="replay_authority_mismatch",
            )
    authority_ref = recorded_ref if recorded_ref is not None else current_ref
    if authority_ref is None:
        return
    from command_center.agentic_policy import (
        AgenticPolicyDenied,
        _load_approval_authority,
        _load_mandate_authority,
    )

    # ``receipt=None`` on both legs: these loaders mutate the receipt they are
    # given (episode/mandate linkage) and fill a budget reservation. A replay
    # owns neither, and passing no receipt keeps this leg a pure re-read.
    if authority_ref.kind == "pilot_mandate":
        _load_mandate_authority(
            context=context,
            authority_ref=authority_ref,
            spec=spec,
            request_hash=request_hash,
        )
        return
    if authority_ref.kind == "approval_episode":
        # ``allow_admitted_async``: an effect that already ran under an approved
        # episode leaves that episode COMPLETED. Refusing the replay for that
        # reason would deny a single-execution replay, so COMPLETED stays
        # executable here -- while the principal, action, request, expiry and the
        # episode's own mandate are still re-read and can still refuse.
        _load_approval_authority(
            context=context,
            authority_ref=authority_ref,
            spec=spec,
            request_hash=request_hash,
            receipt=None,
            allow_admitted_async=True,
        )
        return
    raise AgenticPolicyDenied(
        "unknown authority kind",
        reason_code="authority_kind_unknown",
    )


def _build_receipt(
    *,
    context: CallContext,
    spec: CapabilityActionSpec,
    request: Mapping[str, Any],
    result: Mapping[str, Any],
    request_hash: str,
    idempotency_key: str,
    run: EngineRun | None,
    step_key: str,
    status: str = "succeeded",
    receipt_id: str = "",
    failure_reason_code: str = "",
) -> CapabilityReceipt:
    principal_kind, principal_subject = _principal_receipt_fields(context)
    request_preview = _safe_receipt_summary(
        request,
        schema=spec.request_schema,
        redacted_fields=spec.redaction.request_fields,
    )
    result_preview = _safe_receipt_summary(
        result,
        schema=spec.result_schema,
        redacted_fields=spec.redaction.result_fields,
    )
    return CapabilityReceipt(
        receipt_id=receipt_id or str(uuid4()),
        action_key=spec.key,
        action_version=spec.version,
        organization_id=str(context.org_id),
        principal_kind=principal_kind,
        principal_subject=principal_subject,
        request_hash=request_hash,
        status=status,
        effect=spec.effect,
        mode=spec.mode,
        write_mode_floor=spec.write_mode_floor,
        provider_keys=spec.provider_keys,
        idempotency_key=idempotency_key,
        run_id=str(getattr(run, "id", "") or ""),
        step_key=step_key,
        result_hash=hashlib.sha256(canonical_json(dict(result)).encode("utf-8")).hexdigest(),
        request_preview=request_preview,
        result_preview=result_preview,
        readback_kind=spec.readback.kind,
        failure_reason_code=failure_reason_code,
    )


def _receipt_from_payload(payload: Mapping[str, Any]) -> CapabilityReceipt:
    return CapabilityReceipt(
        receipt_id=str(payload["receipt_id"]),
        action_key=str(payload["action_key"]),
        action_version=int(payload["action_version"]),
        organization_id=str(payload["organization_id"]),
        principal_kind=str(payload["principal_kind"]),
        principal_subject=str(payload["principal_subject"]),
        request_hash=str(payload["request_hash"]),
        status=str(payload["status"]),
        effect=str(payload["effect"]),
        mode=str(payload["mode"]),
        write_mode_floor=str(payload["write_mode_floor"]),
        provider_keys=tuple(payload.get("provider_keys") or ()),
        idempotency_key=str(payload.get("idempotency_key") or ""),
        run_id=str(payload.get("run_id") or ""),
        step_key=str(payload.get("step_key") or ""),
        result_hash=str(payload["result_hash"]),
        request_preview=dict(payload.get("request_preview") or {}),
        result_preview=dict(payload.get("result_preview") or {}),
        readback_kind=str(payload.get("readback_kind") or ""),
        failure_reason_code=str(payload.get("failure_reason_code") or ""),
    )


def _replay_reference(receipt: CapabilityReceipt) -> dict[str, Any]:
    """Return a replay pointer; module readback remains authoritative."""

    return {
        "receipt_id": receipt.receipt_id,
        "status": receipt.status,
        "readback_kind": receipt.readback_kind,
        "result_hash": receipt.result_hash,
    }


def _record_capability_receipt(
    *,
    organization: Any,
    actor: Any | None,
    run: EngineRun | None,
    step: EngineRunStep | None,
    receipt: CapabilityReceipt,
) -> None:
    payload = receipt.to_payload()
    if run is not None:
        create_engine_event(
            run=run,
            step=step,
            event_type="capability_receipt",
            severity=EngineEvent.Severity.INFO,
            message=f"Capability receipt {receipt.action_key} v{receipt.action_version}",
            payload=payload,
        )
        return
    create_configuration_audit_event(
        organization=organization,
        resource_type=ConfigurationAuditEvent.ResourceType.CAPABILITY_ACCESS,
        resource_id=receipt.receipt_id[:80],
        action=ConfigurationAuditEvent.Action.UPDATED,
        surface_key="capability_door",
        action_key=receipt.action_key,
        engine_key="",
        module_key=receipt.action_key.split(".", 1)[0],
        provider_key="",
        target_key="",
        actor=actor,
        payload_preview=payload,
    )


def _typed_error_payload(
    *,
    spec: CapabilityActionSpec,
    exc: Exception,
    request_hash: str,
) -> dict[str, Any]:
    payload = {
        "code": type(exc).__name__,
        "message": str(exc),
        "details": {
            "action_key": spec.key,
            "action_version": spec.version,
            "denial_stage": str(getattr(exc, "denial_stage", "") or ""),
            # The error envelope is a response surface that middleware can log,
            # so its code field obeys the same closed grammar as the receipt's.
            # A rejection leaves it empty rather than copying the rejected value.
            "reason_code": _declared_reason_code(exc),
            "request_hash": request_hash,
        },
    }
    validate_json_schema_instance(payload, spec.error_schema)
    return _redacted_mapping(payload, fields=spec.redaction.error_fields)


def _safe_capability_request_hash(
    *,
    context: CallContext,
    spec: CapabilityActionSpec,
    request: object,
) -> str:
    if isinstance(request, Mapping):
        try:
            return _capability_request_hash(
                context=context,
                spec=spec,
                request=request,
            )
        except (TypeError, ValueError):
            return canonical_request_hash(
                {
                    "org_id": str(context.org_id),
                    "action_key": spec.key,
                    "action_version": spec.version,
                    "invalid_request_type": type(request).__name__,
                }
            )
    return canonical_request_hash(
        {
            "org_id": str(context.org_id),
            "action_key": spec.key,
            "action_version": spec.version,
            "invalid_request_type": type(request).__name__,
        }
    )


#: A reason code is a stable token, never free text. The grammar is CLOSED:
#: ``snake_code`` or ``snake_code:snake_code(.snake_code)*``. Nothing else is
#: accepted, which is what keeps an address, a phone number, a provider body or
#: an API key out of the receipt and the audit row. Every literal reason code in
#: this tree (419 of them, measured) already sits inside this grammar.
_REASON_CODE_MAX_LENGTH = 200
_REASON_CODE_SEGMENT_MAX_LENGTH = 64
_REASON_CODE_RE = re.compile(r"[a-z][a-z0-9_]*(?::[a-z0-9_]+(?:\.[a-z0-9_]+)*)?")
_REASON_CODE_SEGMENT_SPLIT_RE = re.compile(r"[:.]")
_REASON_CODE_SEGMENT_LETTER_RE = re.compile(r"[a-z]")
#: One unbroken alphanumeric run this long is a hash or an API key, not a word.
_SECRET_SHAPED_SEGMENT_RE = re.compile(r"[a-z0-9]{16,}")
_EXCEPTION_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
#: The closed code for an exception whose own class name is not an identifier.
_UNCLASSIFIED_REASON_CODE = "unclassified"


def _is_closed_reason_code(code: str) -> bool:
    """Whether ``code`` is a stable reason token and nothing else."""

    if not code or len(code) > _REASON_CODE_MAX_LENGTH:
        return False
    if not _REASON_CODE_RE.fullmatch(code):
        return False
    for segment in _REASON_CODE_SEGMENT_SPLIT_RE.split(code):
        if len(segment) > _REASON_CODE_SEGMENT_MAX_LENGTH:
            return False
        # A segment with no letter is a number, so it can be an amount, an id or
        # a phone number but never a code word.
        if not _REASON_CODE_SEGMENT_LETTER_RE.search(segment):
            return False
        if _SECRET_SHAPED_SEGMENT_RE.fullmatch(segment):
            return False
    return True


def _declared_reason_code(exc: Exception) -> str:
    """The exception's own reason code when it is closed, else ``""``.

    Used where an absent code must stay absent: the audit row and the error
    envelope keep their existing "no code means no field" shape, and a free-text
    code is dropped there rather than copied.
    """

    code = str(getattr(exc, "reason_code", "") or "").strip()
    return code if _is_closed_reason_code(code) else ""


def _closed_fallback_reason_code(exc: Exception) -> str:
    """A closed code for an exception with no usable code of its own.

    The class name is code-defined, not caller-supplied, so it names WHAT
    happened (a denial, a safe refusal, an unexpected raise) without carrying
    any of the error text. It is itself checked against a closed
    identifier shape, so even a dynamically named class yields a closed code.
    """

    name = type(exc).__name__
    return name if _EXCEPTION_NAME_RE.fullmatch(name) else _UNCLASSIFIED_REASON_CODE


def _failure_reason_code(exc: Exception) -> str:
    """The receipt's ``failure_reason_code``: the exception's own code, else its class.

    Only a value on the closed grammar reaches the receipt. Free text, a phone
    number, an email address, a hash-shaped or an API-key-shaped value is
    REFUSED and replaced by ``_closed_fallback_reason_code`` -- never truncated
    into something that still looks like itself and never copied.
    """

    return _declared_reason_code(exc) or _closed_fallback_reason_code(exc)


def _failure_denial_stage(exc: Exception) -> str:
    explicit = str(getattr(exc, "denial_stage", "") or "").strip()
    if explicit:
        return explicit
    message = str(exc).lower()
    if "request schema violation" in message:
        return "request_validation"
    if "result schema violation" in message:
        return "result_validation"
    if "idempotency" in message or "step_key is required" in message:
        return "idempotency"
    if "actor is not allowed" in message:
        return "rbac"
    if "not entitled" in message:
        return "entitlement"
    if "quota" in message:
        return "quota"
    if "operation" in message and "not declared" in message:
        return "capacity_operation"
    if "capacity" in message:
        return "capacity"
    if "no handler registered" in message:
        return "handler"
    return "handler"


def _persist_capability_failure(
    *,
    context: CallContext,
    organization: Any,
    actor: Any | None,
    system_grant: str,
    spec: CapabilityActionSpec,
    request: Mapping[str, Any],
    request_hash: str,
    normalized_idempotency_key: str,
    durable_idempotency_key: str,
    run: EngineRun | None,
    step_key: str,
    principal_kind: str,
    principal_subject: str,
    exc: Exception,
    invocation_claim_token: UUID | None = None,
    expected_receipt_id: UUID | None = None,
) -> tuple[CapabilityReceipt, bool]:
    scoped_run = run if run is not None and run.organization_id == organization.id else None
    scoped_step_key = step_key if scoped_run is not None else ""
    failure_status = (
        CapabilityInvocationReceipt.Status.DENIED
        if isinstance(exc, CapabilityAccessDenied)
        else CapabilityInvocationReceipt.Status.FAILED
    )
    failure_defaults = {
        "request_hash": request_hash,
        "status": failure_status,
        "principal_kind": principal_kind,
        "principal_subject": principal_subject,
        "effect": spec.effect,
        "mode": spec.mode,
        "run": scoped_run,
        "step_key": scoped_step_key,
        "receipt_payload": {},
        "invocation_claim_token": None,
        "invocation_lease_expires_at": None,
    }
    diagnostic_defaults = {
        **failure_defaults,
        "run": None,
        "step_key": "",
    }
    error_payload = _typed_error_payload(
        spec=spec,
        exc=exc,
        request_hash=request_hash,
    )
    failure_reason_code = _failure_reason_code(exc)
    owns_shared_authority = True
    failed_receipt: CapabilityReceipt | None = None
    receipt_payload_persisted = False
    failure_row: CapabilityInvocationReceipt
    if durable_idempotency_key:
        existing = CapabilityInvocationReceipt.objects.filter(
            organization=organization,
            action_key=spec.key,
            action_version=spec.version,
            idempotency_key=durable_idempotency_key,
        ).first()
        existing_claim_conflicts = bool(
            existing is not None
            and existing.invocation_claim_token is not None
            and existing.invocation_claim_token != invocation_claim_token
        )
        existing_receipt_conflicts = bool(
            existing is not None
            and expected_receipt_id is not None
            and existing.receipt_id != expected_receipt_id
        )
        if existing is not None and (
            existing.request_hash != request_hash
            or existing.status == CapabilityInvocationReceipt.Status.SUCCEEDED
            or existing_claim_conflicts
            or existing_receipt_conflicts
        ):
            owns_shared_authority = False
            failure_row = CapabilityInvocationReceipt.objects.create(
                organization=organization,
                action_key=spec.key,
                action_version=spec.version,
                idempotency_key="",
                **diagnostic_defaults,
            )
        elif existing is not None and invocation_claim_token is not None:
            # Segmented handlers commit their claim before crossing a boundary.
            # Only that exact claimant may finalize the keyed row. A live-key
            # conflict, or an expired owner returning after a reclaimer took
            # over, is recorded separately and cannot clobber current authority.
            failed_receipt = _build_receipt(
                context=context,
                spec=spec,
                request=request,
                result=error_payload,
                request_hash=request_hash,
                idempotency_key=normalized_idempotency_key,
                run=scoped_run,
                step_key=scoped_step_key,
                status=failure_status,
                receipt_id=str(existing.receipt_id),
                failure_reason_code=failure_reason_code,
            )
            exact_failure_defaults = {
                **failure_defaults,
                "receipt_payload": failed_receipt.to_payload(),
            }
            updated = CapabilityInvocationReceipt.objects.filter(
                pk=existing.pk,
                receipt_id=expected_receipt_id,
                invocation_claim_token=invocation_claim_token,
            ).update(**exact_failure_defaults)
            if updated:
                receipt_payload_persisted = True
                failure_row = CapabilityInvocationReceipt.objects.get(pk=existing.pk)
            else:
                owns_shared_authority = False
                failed_receipt = None
                failure_row = CapabilityInvocationReceipt.objects.create(
                    organization=organization,
                    action_key=spec.key,
                    action_version=spec.version,
                    idempotency_key="",
                    **diagnostic_defaults,
                )
        else:
            failure_row, _ = CapabilityInvocationReceipt.objects.update_or_create(
                organization=organization,
                action_key=spec.key,
                action_version=spec.version,
                idempotency_key=durable_idempotency_key,
                defaults=failure_defaults,
            )
    elif invocation_claim_token is not None and expected_receipt_id is not None:
        failed_receipt = _build_receipt(
            context=context,
            spec=spec,
            request=request,
            result=error_payload,
            request_hash=request_hash,
            idempotency_key=normalized_idempotency_key,
            run=scoped_run,
            step_key=scoped_step_key,
            status=failure_status,
            failure_reason_code=failure_reason_code,
            receipt_id=str(expected_receipt_id),
        )
        exact_failure_defaults = {
            **failure_defaults,
            "receipt_payload": failed_receipt.to_payload(),
        }
        updated = CapabilityInvocationReceipt.objects.filter(
            organization=organization,
            receipt_id=expected_receipt_id,
            action_key=spec.key,
            action_version=spec.version,
            invocation_claim_token=invocation_claim_token,
        ).update(**exact_failure_defaults)
        if updated:
            receipt_payload_persisted = True
            failure_row = CapabilityInvocationReceipt.objects.get(
                receipt_id=expected_receipt_id
            )
        else:
            owns_shared_authority = False
            failed_receipt = None
            failure_row = CapabilityInvocationReceipt.objects.create(
                organization=organization,
                action_key=spec.key,
                action_version=spec.version,
                idempotency_key="",
                **diagnostic_defaults,
            )
    else:
        failure_row = CapabilityInvocationReceipt.objects.create(
            organization=organization,
            action_key=spec.key,
            action_version=spec.version,
            idempotency_key="",
            **failure_defaults,
        )

    receipt_run = scoped_run if owns_shared_authority else None
    receipt_step_key = scoped_step_key if owns_shared_authority else ""
    if failed_receipt is None:
        failed_receipt = _build_receipt(
            context=context,
            spec=spec,
            request=request,
            result=error_payload,
            request_hash=request_hash,
            idempotency_key=normalized_idempotency_key,
            run=receipt_run,
            step_key=receipt_step_key,
            status=failure_status,
            failure_reason_code=failure_reason_code,
            receipt_id=str(failure_row.receipt_id),
        )
    if not receipt_payload_persisted:
        failure_row.receipt_payload = failed_receipt.to_payload()
        failure_row.save(
            update_fields=[
                "receipt_payload",
                "invocation_claim_token",
                "invocation_lease_expires_at",
                "updated_at",
            ]
        )

    failed_step = None
    if owns_shared_authority and scoped_run is not None and scoped_step_key:
        failed_step = EngineRunStep.objects.filter(
            organization=organization,
            run=scoped_run,
            step_key=scoped_step_key,
        ).first()
        if failed_step is not None:
            failed_step.status = EngineRunStep.Status.FAILED
            failed_step.blocked_reason = str(exc)[:2000]
            failed_step.output_summary = {
                "capability_receipt": failed_receipt.to_payload(),
            }
            failed_step.save(
                update_fields=[
                    "status",
                    "blocked_reason",
                    "output_summary",
                    "updated_at",
                ]
            )

    # Standalone failures already have a durable CapabilityInvocationReceipt.
    # Emitting a second ConfigurationAuditEvent under CAPABILITY_ACCESS makes
    # one denial appear as two denial audits. Engine runs retain their distinct
    # receipt event because that event stream is the run's execution ledger.
    if owns_shared_authority and scoped_run is not None:
        _record_capability_receipt(
            organization=organization,
            actor=actor,
            run=scoped_run,
            step=failed_step,
            receipt=failed_receipt,
        )
    capability = _get_capability(spec.module_key, spec.capability_key)
    policy_decision_id = str(
        request.get("_capability_capacity_decision_id")
        or getattr(exc, "policy_decision_id", "")
        or ""
    )
    capacity_decision = str(request.get("_capability_capacity_decision") or "")
    capacity_reason_code = str(request.get("_capability_capacity_reason_code") or "")
    if owns_shared_authority and capacity_decision:
        policy = evaluate_capacity_request(
            organization=organization,
            engine_key=str(
                getattr(scoped_run, "engine_key", "")
                or request.get("engine_key")
                or "outbound_pipeline"
            ),
            budget_key=str(request.get("budget_key") or "default"),
            run=scoped_run,
            step=failed_step,
            requested=dict(request.get("capacity_requested") or {}),
            decided_by=f"capability:{spec.key}",
        )
        policy_decision_id = str(policy.id)
        if isinstance(exc, CapabilityAccessDenied):
            exc.policy_decision_id = policy_decision_id
    quota_quantity = request.get("_capability_quota_quantity")
    try:
        normalized_quota_quantity = int(quota_quantity) if quota_quantity is not None else None
    except (TypeError, ValueError):
        normalized_quota_quantity = None
    record_capability_access(
        organization=organization,
        actor=actor,
        module_key=spec.module_key,
        capability_key=spec.capability_key,
        action=spec.action,
        permission_key=_permission_key_for(
            capability=capability,
            module_key=spec.module_key,
            capability_key=spec.capability_key,
            action=spec.action,
        ),
        allowed=False,
        engine_run=scoped_run if owns_shared_authority else None,
        engine_step=failed_step if owns_shared_authority else None,
        access_audit_event_type=capability.access_audit_event_type,
        denial_stage=_failure_denial_stage(exc),
        # ``denial_reason`` stays the operator-facing diagnostic it has always
        # been. ``denial_reason_code`` is a CODE column: a rejected value is
        # dropped here instead of being copied into a durable audit row.
        denial_reason=str(exc),
        denial_reason_code=_declared_reason_code(exc),
        system_actor_reason=system_grant,
        policy_decision_id=policy_decision_id,
        capacity_decision=capacity_decision,
        capacity_reason_code=capacity_reason_code,
        quota_meter_key=capability.quota_meter_key,
        quota_quantity=normalized_quota_quantity,
    )
    observer = _DENIAL_OBSERVERS.get(spec.module_key)
    if owns_shared_authority and observer is not None:
        observer(
            organization=organization,
            actor=actor,
            error=exc,
            capability_key=spec.capability_key,
            action=str(getattr(exc, "action", spec.action) or spec.action),
        )
    if hasattr(exc, "__dict__"):
        setattr(exc, "capability_error", error_payload)
        setattr(exc, "capability_receipt", failed_receipt.to_payload())
    return failed_receipt, owns_shared_authority


def _persist_capability_failure_in_unit(*, organization: Any, **kwargs: Any):
    """Persist a failure receipt inside its own fail-closed tenant unit.

    Reached from the two EARLY failure paths in ``capability_invoke``, which run
    with no enclosing transaction, so ``app.org_id`` cannot be bound
    transaction-locally and a unit is required. The failure that happens AFTER
    the invocation transaction is open does NOT come through here: it binds as
    the first statement of its own atomic, and a nested unit's exit would clear
    the GUC for the rest of that transaction.
    """

    with tenant_database_unit(
        require_organization_id(organization), using=current_tenant_db_alias()
    ):
        return _persist_capability_failure(organization=organization, **kwargs)


def capability_invoke(
    context: CallContext,
    key: str,
    request: Mapping[str, Any],
    *,
    version: int | None = None,
    idempotency_key: str | None = None,
    run: EngineRun | None = None,
    step_key: str | None = None,
    policy_context: Mapping[str, Any] | None = None,
) -> CapabilityInvocationOutcome:
    """Invoke one versioned action through the sole D14-D20 capability door."""

    try:
        spec = get_capability_action_spec(key, version)
    except KeyError as exc:
        raise CapabilityInvocationError(str(exc)) from exc

    request_payload = dict(request) if isinstance(request, Mapping) else {}
    organization: Any
    actor: Any | None
    system_grant: str
    try:
        organization, actor, system_grant = _resolve_call_context(context, spec)
    except Exception as exc:
        failure_organization = None
        if isinstance(context, CallContext):
            failure_organization = find_command_center_organization_by_id(str(context.org_id))
        if failure_organization is not None:
            request_hash = _safe_capability_request_hash(
                context=context,
                spec=spec,
                request=request,
            )
            supplied_idempotency_key = str(idempotency_key or "").strip()
            normalized_idempotency_key = (
                ("sha256:" + hashlib.sha256(supplied_idempotency_key.encode("utf-8")).hexdigest())
                if supplied_idempotency_key
                else (request_hash if spec.idempotency.required else "")
            )
            scoped_run = (
                run if run is not None and run.organization_id == failure_organization.id else None
            )
            normalized_step_key = str(step_key or "").strip() if scoped_run is not None else ""
            durable_idempotency_key = (
                f"run:{scoped_run.id}:{normalized_step_key}:{normalized_idempotency_key}"
                if scoped_run is not None and normalized_idempotency_key
                else normalized_idempotency_key
            )
            principal_kind, principal_subject = _principal_receipt_fields(context)
            attempted_system_grant = (
                context.principal.grant if isinstance(context.principal, SystemPrincipal) else ""
            )
            _persist_capability_failure_in_unit(
                context=context,
                organization=failure_organization,
                actor=None,
                system_grant=attempted_system_grant,
                spec=spec,
                request=request_payload,
                request_hash=request_hash,
                normalized_idempotency_key=normalized_idempotency_key,
                durable_idempotency_key=durable_idempotency_key,
                run=scoped_run,
                step_key=normalized_step_key,
                principal_kind=principal_kind,
                principal_subject=principal_subject,
                exc=exc,
            )
        raise

    normalized_step_key = str(step_key or "").strip()
    request_hash = _safe_capability_request_hash(
        context=context,
        spec=spec,
        request=request,
    )
    supplied_idempotency_key = str(idempotency_key or "").strip()
    normalized_idempotency_key = (
        ("sha256:" + hashlib.sha256(supplied_idempotency_key.encode("utf-8")).hexdigest())
        if supplied_idempotency_key
        else (request_hash if spec.idempotency.required else "")
    )
    principal_kind, principal_subject = _principal_receipt_fields(context)
    durable_idempotency_key = (
        f"run:{run.id}:{normalized_step_key}:{normalized_idempotency_key}"
        if run is not None and normalized_idempotency_key
        else normalized_idempotency_key
    )
    try:
        if not isinstance(request, Mapping):
            raise CapabilityInvocationError("capability request must be an object")
        try:
            validate_json_schema_instance(request, spec.request_schema)
        except CapabilitySchemaError as exc:
            raise CapabilityInvocationError(
                f"request schema violation for {spec.key} v{spec.version}: {exc}"
            ) from exc
        if run is not None and run.organization_id != organization.id:
            raise CapabilityAccessDenied(
                "engine run does not belong to CallContext organization",
                denial_stage="tenant_scope",
                reason_code="run_org_mismatch",
            )
        _enforce_write_mode_floor(spec=spec, run=run)
        if (
            spec.idempotency.required
            and run is None
            and spec.effect == "local_write"
            and not supplied_idempotency_key
        ):
            raise CapabilityInvocationError(
                f"explicit idempotency_key is required for direct local write {spec.key}"
            )
        if spec.idempotency.required and run is not None and not normalized_step_key:
            raise CapabilityInvocationError(
                f"step_key is required for per-run idempotency on {spec.key}"
            )
        if (
            (spec.module_key, spec.capability_key, spec.action, spec.version)
            == ("sequence_builder", "sequence_draft_management", "write", 4)
            and request.get("operation") == "persist_draft"
            and supplied_idempotency_key
            and "idempotency_key" in request
            and request["idempotency_key"] != supplied_idempotency_key
        ):
            raise CapabilityInvocationError(
                "inline idempotency_key must match the supplied idempotency_key"
            )
    except Exception as exc:
        _persist_capability_failure_in_unit(
            context=context,
            organization=organization,
            actor=actor,
            system_grant=system_grant,
            spec=spec,
            request=request_payload,
            request_hash=request_hash,
            normalized_idempotency_key=normalized_idempotency_key,
            durable_idempotency_key=durable_idempotency_key,
            run=run,
            step_key=normalized_step_key,
            principal_kind=principal_kind,
            principal_subject=principal_subject,
            exc=exc,
        )
        raise

    invocation_request = dict(request)
    if supplied_idempotency_key:
        invocation_request["idempotency_key"] = supplied_idempotency_key
    if system_grant:
        invocation_request["system_actor_reason"] = system_grant
    authority_decision = None
    using = current_tenant_db_alias()
    registered_handler = _HANDLERS.get(
        (spec.module_key, spec.capability_key, spec.action, spec.version)
    ) or _HANDLERS.get((spec.module_key, spec.capability_key, spec.action))
    segmented_transactions = bool(
        getattr(registered_handler, "segmented_capability_transactions", False)
    )
    segmented_claim_token = uuid4() if segmented_transactions else None
    segmented_lease_expires_at = (
        timezone.now() + timedelta(seconds=_SEGMENTED_CAPABILITY_LEASE_SECONDS)
        if segmented_transactions
        else None
    )
    receipt_row: CapabilityInvocationReceipt | None = None
    try:
        with ExitStack() as transaction_stack:
            transaction_stack.enter_context(transaction.atomic(using=using))
            # First statement of this owned atomic: bind ``app.org_id`` before the
            # idempotency receipt lock and the authority resolution below (see
            # ``bind_organization_in_current_transaction``).
            bind_organization_in_current_transaction(organization, using=using)
            receipt_created: bool
            if durable_idempotency_key:
                (
                    receipt_row,
                    receipt_created,
                ) = (
                    CapabilityInvocationReceipt.objects.using(using)
                    .select_for_update()
                    .get_or_create(
                        organization=organization,
                        action_key=spec.key,
                        action_version=spec.version,
                        idempotency_key=durable_idempotency_key,
                        defaults={
                            "request_hash": request_hash,
                            "status": CapabilityInvocationReceipt.Status.PENDING,
                            "principal_kind": principal_kind,
                            "principal_subject": principal_subject,
                            "effect": spec.effect,
                            "mode": spec.mode,
                            "run": run,
                            "step_key": normalized_step_key,
                            "invocation_claim_token": segmented_claim_token,
                            "invocation_lease_expires_at": segmented_lease_expires_at,
                        },
                    )
                )
                if not receipt_created:
                    # PRINCIPAL SCOPE, BEFORE ANY RECEIPT DETAIL. An idempotency
                    # key belongs to the principal that created it; a same-tenant
                    # actor presenting another principal's key is refused before
                    # the request hash is compared, so the refusal reveals nothing
                    # about the stored request and never returns the stored result.
                    if not _replay_principal_matches(
                        receipt_row=receipt_row,
                        principal_kind=principal_kind,
                        principal_subject=principal_subject,
                    ):
                        raise CapabilityAccessDenied(
                            "idempotency key belongs to a different principal",
                            denial_stage="idempotency",
                            reason_code="idempotency_key_principal_mismatch",
                        )
                    if receipt_row.request_hash != request_hash:
                        raise CapabilityInvocationError(
                            "idempotency key is already bound to a different request"
                        )
                    # CURRENT AUTHORITY, NOT THE STORED ONE. Both terminal replay
                    # outcomes are served out of the receipt, so both must re-read
                    # what the caller may do NOW (a revoked grant or an expired
                    # mandate must not be satisfied by a cached success or a cached
                    # pending approval). The re-read is read-only: the effect stays
                    # single-execution.
                    if (
                        receipt_row.status == CapabilityInvocationReceipt.Status.SUCCEEDED
                        and receipt_row.receipt_payload
                    ):
                        receipt = _receipt_from_payload(receipt_row.receipt_payload)
                        _reassert_replay_authority(
                            context=context,
                            spec=spec,
                            organization=organization,
                            actor=actor,
                            system_grant=system_grant,
                            engine_run=run,
                            engine_step=None,
                            request_hash=request_hash,
                            authority_row=receipt_row,
                        )
                        return CapabilityInvocationOutcome(
                            result=_replay_reference(receipt),
                            receipt=receipt,
                            replayed=True,
                        )
                    if (
                        receipt_row.status == CapabilityInvocationReceipt.Status.PENDING_APPROVAL
                        and receipt_row.approval_episode_id
                    ):
                        from command_center.agentic_policy import approval_required_payload

                        _reassert_replay_authority(
                            context=context,
                            spec=spec,
                            organization=organization,
                            actor=actor,
                            system_grant=system_grant,
                            engine_run=run,
                            engine_step=None,
                            request_hash=request_hash,
                            authority_row=receipt_row,
                            pending_approval=True,
                        )
                        pending_result = approval_required_payload(receipt_row.approval_episode)
                        receipt = _receipt_from_payload(receipt_row.receipt_payload)
                        return CapabilityInvocationOutcome(
                            result=pending_result,
                            receipt=receipt,
                            replayed=True,
                        )
                    if receipt_row.status == CapabilityInvocationReceipt.Status.PENDING:
                        claim_is_live = bool(
                            receipt_row.invocation_lease_expires_at
                            and receipt_row.invocation_lease_expires_at > timezone.now()
                        )
                        owner_matches = (
                            receipt_row.principal_kind == principal_kind
                            and receipt_row.principal_subject == principal_subject
                        )
                        if not segmented_transactions or claim_is_live or not owner_matches:
                            raise CapabilityAccessDenied(
                                "capability invocation with this idempotency key is already pending",
                                denial_stage="idempotency",
                                reason_code="invocation_pending",
                            )
                    receipt_row.status = CapabilityInvocationReceipt.Status.PENDING
                    receipt_row.receipt_payload = {}
                    receipt_row.invocation_claim_token = segmented_claim_token
                    receipt_row.invocation_lease_expires_at = segmented_lease_expires_at
                    receipt_row.save(
                        update_fields=[
                            "status",
                            "receipt_payload",
                            "invocation_claim_token",
                            "invocation_lease_expires_at",
                            "updated_at",
                        ]
                    )
            else:
                receipt_row = CapabilityInvocationReceipt.objects.create(
                    organization=organization,
                    action_key=spec.key,
                    action_version=spec.version,
                    request_hash=request_hash,
                    idempotency_key="",
                    status=CapabilityInvocationReceipt.Status.PENDING,
                    principal_kind=principal_kind,
                    principal_subject=principal_subject,
                    effect=spec.effect,
                    mode=spec.mode,
                    run=run,
                    step_key=normalized_step_key,
                    invocation_claim_token=segmented_claim_token,
                    invocation_lease_expires_at=segmented_lease_expires_at,
                )
                receipt_created = True
            from command_center.agentic_policy import (
                authorize_capability_invocation,
                finalize_authority_invocation,
            )

            authority_decision = authorize_capability_invocation(
                context=context,
                spec=spec,
                request=request,
                request_hash=request_hash,
                idempotency_key=normalized_idempotency_key,
                run=run,
                receipt=receipt_row,
                policy_context=policy_context,
            )
            if authority_decision.pending_result is not None:
                pending_result = dict(authority_decision.pending_result)
                receipt = _build_receipt(
                    context=context,
                    spec=spec,
                    request=request,
                    result=pending_result,
                    request_hash=request_hash,
                    idempotency_key=normalized_idempotency_key,
                    run=run,
                    step_key=normalized_step_key,
                    status=CapabilityInvocationReceipt.Status.PENDING_APPROVAL,
                    receipt_id=str(receipt_row.receipt_id),
                )
                receipt_row.status = CapabilityInvocationReceipt.Status.PENDING_APPROVAL
                receipt_row.receipt_payload = receipt.to_payload()
                receipt_row.invocation_claim_token = None
                receipt_row.invocation_lease_expires_at = None
                receipt_row.save(
                    update_fields=[
                        "status",
                        "receipt_payload",
                        "invocation_claim_token",
                        "invocation_lease_expires_at",
                        "updated_at",
                    ]
                )
                _record_capability_receipt(
                    organization=organization,
                    actor=actor,
                    run=run,
                    step=None,
                    receipt=receipt,
                )
                return CapabilityInvocationOutcome(
                    result=pending_result,
                    receipt=receipt,
                    replayed=False,
                )
            engine_step: EngineRunStep | None = None
            if run is not None and normalized_step_key:
                engine_step, created = (
                    EngineRunStep.objects.using(using)
                    .select_for_update()
                    .get_or_create(
                        organization=organization,
                        run=run,
                        step_key=normalized_step_key,
                        defaults={
                            "status": EngineRunStep.Status.RUNNING,
                            "module_key": spec.module_key,
                            "capability_key": spec.capability_key,
                            "request_hash": request_hash,
                            "input_summary": {
                                "action_key": spec.key,
                                "action_version": spec.version,
                                "request_hash": request_hash,
                            },
                        },
                    )
                )
                if not created:
                    if engine_step.request_hash and engine_step.request_hash != request_hash:
                        raise CapabilityInvocationError(
                            f"step {normalized_step_key!r} already has a different request hash"
                        )
                    recorded = dict(engine_step.output_summary or {}).get("capability_receipt")
                    if engine_step.status == EngineRunStep.Status.COMPLETED and isinstance(
                        recorded, Mapping
                    ):
                        receipt = _receipt_from_payload(recorded)
                        # THE STEP-LEVEL REPLAY IS A REPLAY TOO, and it short-circuits
                        # before the handler gates. Same two rules as the receipt
                        # path: only the recording principal, and only while it still
                        # holds the authority today. Read-only; the step stays done.
                        if not _replay_principal_matches(
                            receipt_row=receipt,
                            principal_kind=principal_kind,
                            principal_subject=principal_subject,
                        ):
                            raise CapabilityAccessDenied(
                                "idempotency key belongs to a different principal",
                                denial_stage="idempotency",
                                reason_code="idempotency_key_principal_mismatch",
                            )
                        _reassert_replay_authority(
                            context=context,
                            spec=spec,
                            organization=organization,
                            actor=actor,
                            system_grant=system_grant,
                            engine_run=run,
                            engine_step=engine_step,
                            request_hash=request_hash,
                            authority_row=receipt_row,
                        )
                        return CapabilityInvocationOutcome(
                            result=_replay_reference(receipt),
                            receipt=receipt,
                            replayed=True,
                        )
                    engine_step.request_hash = request_hash
                    engine_step.status = EngineRunStep.Status.RUNNING
                    engine_step.module_key = spec.module_key
                    engine_step.capability_key = spec.capability_key
                    engine_step.input_summary = {
                        "action_key": spec.key,
                        "action_version": spec.version,
                        "request_hash": request_hash,
                    }
                    engine_step.save(
                        update_fields=[
                            "request_hash",
                            "status",
                            "module_key",
                            "capability_key",
                            "input_summary",
                            "updated_at",
                        ]
                    )

            bound_effect_authority = None
            authority_ref = getattr(context, "authority_ref", None)
            if authority_ref is not None and (
                spec.mode == "async" or spec.effect == "async_effect"
            ):
                from task_outbox.contracts import BoundEffectAuthority

                bound_effect_authority = BoundEffectAuthority(
                    kind=authority_ref.kind,
                    authority_id=authority_ref.authority_id,
                    authority_version=authority_ref.authority_version,
                    action_key=spec.key,
                    action_version=spec.version,
                    capability_receipt_id=receipt_row.receipt_id,
                    request_hash=request_hash,
                    budget_reservation_id=(
                        authority_decision.reservation.id
                        if authority_decision.reservation is not None
                        else None
                    ),
                )
            if segmented_transactions:
                # Commit idempotency and policy authority before the handler
                # crosses a source or child-control boundary.
                transaction_stack.close()
            result = _execute_capability(
                module_key=spec.module_key,
                capability_key=spec.capability_key,
                action=spec.action,
                organization=organization,
                actor=actor,
                engine_run=run,
                payload=invocation_request,
                engine_step=engine_step,
                emit_audit=True,
                action_spec=spec,
                trusted_system_grant=system_grant,
                authority_ref=getattr(context, "authority_ref", None),
                bound_effect_authority=bound_effect_authority,
            )
            if segmented_transactions:
                transaction_stack.enter_context(transaction.atomic(using=using))
                # RE-ESTABLISH THE BIND THE SEGMENTED CLOSE DISCARDED. The bind
                # issued as the first statement of the first atomic was
                # TRANSACTION-LOCAL, so ``transaction_stack.close()`` above
                # discarded it with that transaction. Every statement in this
                # new one -- the receipt relock, the engine-step relock, the
                # receipt save and the finalization -- would otherwise run with
                # no ``app.org_id``, which is the tripwire's ``txn=open`` class.
                # This is the only re-entry into a transaction on the segmented
                # path, so one bind here covers the whole tail.
                bind_organization_in_current_transaction(organization, using=using)
                receipt_row = (
                    CapabilityInvocationReceipt.objects.using(using)
                    .select_for_update()
                    .get(pk=receipt_row.pk)
                )
                if receipt_row.invocation_claim_token != segmented_claim_token:
                    raise CapabilityAccessDenied(
                        "capability invocation claim changed before finalization",
                        denial_stage="idempotency",
                        reason_code="invocation_claim_changed",
                    )
                if engine_step is not None:
                    engine_step = (
                        EngineRunStep.objects.using(using)
                        .select_for_update()
                        .get(pk=engine_step.pk)
                    )
            receipt = _build_receipt(
                context=context,
                spec=spec,
                request=request,
                result=result,
                request_hash=request_hash,
                idempotency_key=normalized_idempotency_key,
                run=run,
                step_key=normalized_step_key,
                status=(
                    CapabilityInvocationReceipt.Status.PENDING
                    if bound_effect_authority is not None
                    else CapabilityInvocationReceipt.Status.SUCCEEDED
                ),
                receipt_id=str(receipt_row.receipt_id),
            )
            receipt_row.status = receipt.status
            receipt_row.receipt_payload = receipt.to_payload()
            receipt_row.invocation_claim_token = None
            receipt_row.invocation_lease_expires_at = None
            receipt_update_fields = [
                "status",
                "receipt_payload",
                "invocation_claim_token",
                "invocation_lease_expires_at",
                "updated_at",
            ]
            # RECORD WHAT AUTHORIZED THE EFFECT, on the column that already
            # exists for it. A replay must re-read the authority that actually
            # authorized the stored result; without this link a caller could
            # replay with no ``authority_ref`` and skip the mandate check.
            if (
                receipt_row.mandate_version_id is None
                and authority_decision is not None
                and authority_decision.mandate_version is not None
            ):
                receipt_row.mandate_version = authority_decision.mandate_version
                receipt_update_fields.append("mandate_version")
            receipt_row.save(update_fields=receipt_update_fields)
            if bound_effect_authority is None:
                finalize_authority_invocation(
                    decision=authority_decision,
                    receipt=receipt_row,
                    succeeded=True,
                )
            if engine_step is not None:
                engine_step.status = (
                    EngineRunStep.Status.RUNNING
                    if bound_effect_authority is not None
                    else EngineRunStep.Status.COMPLETED
                )
                engine_step.output_summary = {
                    "capability_receipt": receipt.to_payload(),
                }
                engine_step.save(update_fields=["status", "output_summary", "updated_at"])
            _record_capability_receipt(
                organization=organization,
                actor=actor,
                run=run,
                step=engine_step,
                receipt=receipt,
            )
            return CapabilityInvocationOutcome(result=result, receipt=receipt)
    except Exception as exc:
        with transaction.atomic(using=using):
            # First statement of this owned atomic: bind ``app.org_id`` before the
            # failure receipt read/write in the callee (see ``bind_organization_in_current_transaction``).
            bind_organization_in_current_transaction(organization, using=using)
            failed_receipt, owns_shared_authority = _persist_capability_failure(
                context=context,
                organization=organization,
                actor=actor,
                system_grant=system_grant,
                spec=spec,
                request=invocation_request,
                request_hash=request_hash,
                normalized_idempotency_key=normalized_idempotency_key,
                durable_idempotency_key=durable_idempotency_key,
                run=run,
                step_key=normalized_step_key,
                principal_kind=principal_kind,
                principal_subject=principal_subject,
                exc=exc,
                invocation_claim_token=segmented_claim_token,
                expected_receipt_id=(
                    receipt_row.receipt_id if receipt_row is not None else None
                ),
            )
            if (
                owns_shared_authority
                and getattr(context, "authority_ref", None) is not None
                and context.authority_ref.kind == "pilot_mandate"
                and getattr(exc, "denial_stage", "") == "agentic_policy"
            ):
                from command_center.agentic_policy import _apply_authority_denial_stop

                _apply_authority_denial_stop(
                    context=context,
                    authority_ref=context.authority_ref,
                    reason_code=str(
                        getattr(exc, "reason_code", "") or "policy_denial"
                    ),
                )
            if authority_decision is not None and owns_shared_authority:
                from command_center.agentic_policy import finalize_authority_invocation

                failure_row = CapabilityInvocationReceipt.objects.filter(
                    receipt_id=failed_receipt.receipt_id
                ).first()
                if failure_row is not None:
                    finalize_authority_invocation(
                        decision=authority_decision,
                        receipt=failure_row,
                        succeeded=False,
                    )
        raise


def discover_capability_actions(
    context: CallContext,
    *,
    include_schemas: bool = True,
    only_action: tuple[str, int] | None = None,
    only_action_keys: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Return complete deterministic discovery filtered by current authorization.

    ``only_action`` is a ``(key, version)`` pair that limits the walk to that
    one action. Each action's decision depends only on the caller and that
    action, never on another action, so the narrowed result holds the same row
    the full walk would hold for it (or none when it is denied). A caller that
    only asks "is this one action available?" passes it instead of paying a
    permission check for every catalog entry. ``only_action_keys`` limits the
    walk the same way to every version of the named action keys.

    The role, each entitlement key and the role's override rows are read once
    per call (``_DiscoveryAuthorization``), not once per action.
    """

    organization, actor, system_grant = _resolve_call_context(context)
    with command_center_entitlement_read_once():
        return _discover_capability_actions(
            organization=organization,
            actor=actor,
            system_grant=system_grant,
            principal=context.principal,
            include_schemas=include_schemas,
            only_action=only_action,
            only_action_keys=only_action_keys,
        )


def _discover_capability_actions(
    *,
    organization: Any,
    actor: Any | None,
    system_grant: str,
    principal: Any,
    include_schemas: bool,
    only_action: tuple[str, int] | None,
    only_action_keys: frozenset[str] | None,
) -> dict[str, Any]:
    authorization = _DiscoveryAuthorization(organization=organization, actor=actor)
    modules: dict[str, dict[str, Any]] = {}
    for spec in iter_capability_action_specs():
        if only_action is not None and (spec.key, spec.version) != only_action:
            continue
        if only_action_keys is not None and spec.key not in only_action_keys:
            continue
        capability = _get_capability(spec.module_key, spec.capability_key)
        if isinstance(principal, SystemPrincipal):
            allowed = bool(
                system_grant
                and system_grant in spec.system_grants
                and authorization.entitlement_enabled(capability.entitlement_key)
            )
        else:
            permission_key = _permission_key_for(
                capability=capability,
                module_key=spec.module_key,
                capability_key=spec.capability_key,
                action=spec.action,
            )
            allowed = authorization.entitlement_enabled(
                capability.entitlement_key
            ) and check_capability_permission(
                organization=organization,
                actor=actor,
                permission_key=permission_key,
                module_key=spec.module_key,
                capability_key=spec.capability_key,
                action=spec.action,
                # THE CONTRACT'S OWN ROLE ALLOWANCE, or discovery answers a
                # narrower question than the door does. Both invocation paths
                # (``invoke_capability_action`` and the authorized re-check in
                # ``_reassert_replay_authority``) pass it; omitting it here made
                # a capability that declares ``allowed_roles`` invisible to a
                # non-admin in discovery while the same actor could invoke it.
                # ``capability_actions_available_for_request`` -- Aria's Research
                # preflight -- is built on this walk, so the omission refused
                # Research to every ``user`` on an entitled tenant while
                # ``/api/v1/me/entitlements/`` told them it was on.
                allowed_roles=capability.allowed_roles,
                discovery_authorization=authorization,
            )
        if not allowed:
            continue
        module = modules.setdefault(
            spec.module_key,
            {"key": spec.module_key, "capabilities": {}},
        )
        capability_node = module["capabilities"].setdefault(
            spec.capability_key,
            {"key": spec.capability_key, "actions": []},
        )
        # Authorization lookups need identities, not a deep copy of every schema.
        payload = spec.to_discovery_payload() if include_schemas else {
            "key": spec.key,
            "version": spec.version,
            "module_key": spec.module_key,
            "capability_key": spec.capability_key,
            "action": spec.action,
            "description": spec.description,
        }
        capability_node["actions"].append(payload)

    serialized_modules = []
    for module_key in sorted(modules):
        module = modules[module_key]
        serialized_modules.append(
            {
                "key": module["key"],
                "capabilities": [
                    module["capabilities"][capability_key]
                    for capability_key in sorted(module["capabilities"])
                ],
            }
        )
    return {
        "schema_version": "capability-discovery.v1",
        "organization_id": str(organization.id),
        "modules": serialized_modules,
    }
