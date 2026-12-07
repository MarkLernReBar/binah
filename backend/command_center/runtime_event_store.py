"""Command Center runtime/event persistence boundary."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, Sequence

from django.db import connections, transaction
from django.db.models import Q

from command_center.alert_event_store import alert_warning_severity, create_alert_event
from command_center.reason_codes import normalize_reason_code
from task_outbox.tenant_units import (
    TenantDatabaseUnitError,
    bind_organization_session,
    tenant_database_unit_if_unbound,
)
from tenancy.connection_manager import current_tenant_db_alias

from .control_plane_read_model import (
    active_capacity_budget,
    active_policy_configuration,
    capacity_usage_today,
    running_engine_run_count,
)
from .engine_run_lease import next_lease_expiry
from .models import (
    CapacityBudget,
    ConfigurationAuditEvent,
    DataMovementEvent,
    EngineEnablement,
    EngineEvent,
    EngineRun,
    EngineRunStep,
    ModuleEnablement,
    PolicyConfiguration,
    PolicyDecision,
)
from .registry import get_architecture
from .tenant_binding import bound_organization_leg, organization_identity

_ROUTING_EVIDENCE_KEYS = frozenset(
    {
        "provider_key",
        "contract_version",
        "predicate_key",
        "predicate_version",
        "policy_version",
        "mapping_version",
        "status",
        "reason_code",
        "evidence_available",
        "correlation_id",
    }
)


# ---------------------------------------------------------------------------
# The shared in-transaction ``app.org_id`` bind for this surface
# ---------------------------------------------------------------------------
#
# ONE HOME FOR THE BIND A CALLER'S OWN ATOMIC NEEDS. ``bind_organization_session``
# issues a transaction-local (``is_local=true``) ``set_config``, so it must run as
# the first statement of the transaction that owns the work and it clears at that
# transaction's end. ``tenant_database_unit`` cannot be used for those sites: it
# opens and closes its OWN atomic, and its exit writes an empty ``app.org_id`` for
# the rest of the enclosing transaction, which is the silent unbind this slice
# repairs. It lives here because every Command Center runtime module already
# imports this one, so the bind is written once rather than copied per call site.


def require_organization_id(organization: Any) -> str:
    """Return a non-empty organization identifier string, or refuse.

    Accepts a model instance (``.pk``) or a raw identifier. A ``None``, an empty
    string and a whitespace-only string are all refused, because each would
    stringify to an empty ``app.org_id`` that no policy matches.
    """

    value = str(getattr(organization, "pk", None) or organization or "").strip()
    if not value:
        raise TenantDatabaseUnitError(
            "an organization is required to bind app.org_id; a missing "
            "organization must never be written as an empty bind"
        )
    return value


def bind_organization_in_current_transaction(organization: Any, *, using: str) -> str:
    """Bind ``app.org_id`` for the atomic on ``using`` the CALLER has entered.

    Call as the FIRST statement inside ``transaction.atomic(using=using)``. The
    bind is transaction-local, so it needs no explicit clear: it resets when the
    caller's transaction ends. A failed bind raises rather than returning, so no
    statement runs believing RLS is bound when it is not.
    """

    organization_id = require_organization_id(organization)
    if not bind_organization_session(organization_id, using=using):
        raise TenantDatabaseUnitError(
            "refusing to run tenant work with app.org_id unset: the bind failed "
            f"for organization {organization_id!r} on alias {using!r}"
        )
    return organization_id


def pseudonymous_reference(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest() if normalized else ""


def redact_provider_routing_evidence(
    evidence: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Allowlist durable routing evidence; raw provider values never persist."""

    redacted: dict[str, Any] = {}
    for key, value in dict(evidence or {}).items():
        normalized_key = str(key)
        if normalized_key not in _ROUTING_EVIDENCE_KEYS:
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            redacted[normalized_key] = value
    return redacted


def module_enablement_enabled_status() -> str:
    """Return the status value for enabled module rows."""

    return str(ModuleEnablement.Status.ENABLED)


def module_enablement_draft_status() -> str:
    """Return the status value for draft module rows."""

    return str(ModuleEnablement.Status.DRAFT)


def engine_enablement_enabled_status() -> str:
    """Return the status value for enabled engine rows."""

    return str(EngineEnablement.Status.ENABLED)


def engine_enablement_paused_status() -> str:
    """Return the status value for paused engine rows."""

    return str(EngineEnablement.Status.PAUSED)


def engine_enablement_draft_status() -> str:
    """Return the status value for draft engine rows."""

    return str(EngineEnablement.Status.DRAFT)


def engine_run_created_status() -> str:
    """Return the status value for created engine runs."""

    return str(EngineRun.Status.CREATED)


def engine_run_running_status() -> str:
    """Return the status value for running engine runs."""

    return str(EngineRun.Status.RUNNING)


def engine_run_blocked_status() -> str:
    """Return the status value for blocked engine runs."""

    return str(EngineRun.Status.BLOCKED)


def engine_run_failed_status() -> str:
    """Return the status value for failed engine runs."""

    return str(EngineRun.Status.FAILED)


def engine_run_completed_status() -> str:
    """Return the status value for completed engine runs."""

    return str(EngineRun.Status.COMPLETED)


def engine_run_dry_run_safety_mode() -> str:
    """Return the dry-run safety mode value for engine runs."""

    return str(EngineRun.SafetyMode.DRY_RUN)


def engine_step_running_status() -> str:
    """Return the status value for running engine steps."""

    return str(EngineRunStep.Status.RUNNING)


def engine_step_completed_status() -> str:
    """Return the status value for completed engine steps."""

    return str(EngineRunStep.Status.COMPLETED)


def engine_step_blocked_status() -> str:
    """Return the status value for blocked engine steps."""

    return str(EngineRunStep.Status.BLOCKED)


def engine_step_failed_status() -> str:
    """Return the status value for failed engine steps."""

    return str(EngineRunStep.Status.FAILED)


def engine_event_info_severity() -> str:
    """Return the info severity value for engine events."""

    return str(EngineEvent.Severity.INFO)


def engine_event_warning_severity() -> str:
    """Return the warning severity value for engine events."""

    return str(EngineEvent.Severity.WARNING)


def engine_event_error_severity() -> str:
    """Return the error severity value for engine events."""

    return str(EngineEvent.Severity.ERROR)


def engine_event_blocker_severity() -> str:
    """Return the blocker severity value for engine events."""

    return str(EngineEvent.Severity.BLOCKER)


def policy_decision_allow_value() -> str:
    """Return the allow value for policy decisions."""

    return str(PolicyDecision.Decision.ALLOW)


def policy_decision_review_value() -> str:
    """Return the review value for policy decisions."""

    return str(PolicyDecision.Decision.REVIEW)


def policy_decision_transform_value() -> str:
    """Return the transform value for policy decisions."""

    return str(PolicyDecision.Decision.TRANSFORM)


def policy_decision_block_value() -> str:
    """Return the block value for policy decisions."""

    return str(PolicyDecision.Decision.BLOCK)


def policy_decision_values() -> tuple[str, ...]:
    """Return all supported policy decision values."""

    return tuple(str(value) for value in PolicyDecision.Decision.values)


def data_movement_planned_status() -> str:
    """Return the planned status value for data movement events."""

    return str(DataMovementEvent.Status.PLANNED)


def data_movement_succeeded_status() -> str:
    """Return the succeeded status value for data movement events."""

    return str(DataMovementEvent.Status.SUCCEEDED)


def data_movement_failed_status() -> str:
    """Return the failed status value for data movement events."""

    return str(DataMovementEvent.Status.FAILED)


def data_movement_blocked_status() -> str:
    """Return the blocked status value for data movement events."""

    return str(DataMovementEvent.Status.BLOCKED)


def data_movement_skipped_status() -> str:
    """Return the skipped status value for data movement events."""

    return str(DataMovementEvent.Status.SKIPPED)


def data_movement_read_operation() -> str:
    """Return the read operation value for data movement events."""

    return str(DataMovementEvent.Operation.READ)


def data_movement_readback_operation() -> str:
    """Return the readback operation value for data movement events."""

    return str(DataMovementEvent.Operation.READBACK)


def data_movement_dry_run_write_operation() -> str:
    """Return the dry-run write operation value for data movement events."""

    return str(DataMovementEvent.Operation.DRY_RUN_WRITE)


def data_movement_write_operation() -> str:
    """Return the write operation value for data movement events."""

    return str(DataMovementEvent.Operation.WRITE)


def data_movement_validation_operation() -> str:
    """Return the validation operation value for data movement events."""

    return str(DataMovementEvent.Operation.VALIDATION)


def data_movement_payload_hash(payload: Mapping[str, Any]) -> str:
    """Return the stable hash used for data movement preview payloads."""

    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def capacity_budget_active_status() -> str:
    """Return the status value for active capacity budget rows."""

    return str(CapacityBudget.Status.ACTIVE)


def _positive_int(value: Any) -> int:
    try:
        parsed = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _capacity_config_limit(budget: Any, key: str) -> int:
    config = budget.config if isinstance(budget.config, Mapping) else {}
    return _positive_int(config.get(key))


def active_capacity_budget_row(
    *,
    organization: Any,
    engine_key: str,
    budget_key: str,
) -> CapacityBudget | None:
    """Return the latest active capacity budget row for runtime enforcement."""

    return active_capacity_budget(
        organization=organization,
        engine_key=engine_key,
        budget_key=budget_key,
    )


def active_policy_configuration_row(
    *,
    organization: Any,
    engine_key: str,
    policy_key: str,
) -> PolicyConfiguration | None:
    """Return the latest active policy configuration row for runtime enforcement."""

    return active_policy_configuration(
        organization=organization,
        engine_key=engine_key,
        policy_key=policy_key,
    )


def _policy_decision_from_configuration(
    policy_config: Any, *, default_decision: str
) -> str:
    configured_decision = str(
        policy_config.config.get("decision")
        or policy_config.config.get("default_decision")
        or ""
    )
    if configured_decision in policy_decision_values():
        return configured_decision

    mode_decisions = {
        "allow": policy_decision_allow_value(),
        "live": policy_decision_allow_value(),
        "dry_run": policy_decision_allow_value(),
        "read_only": policy_decision_allow_value(),
        "review": policy_decision_review_value(),
        "approval_required": policy_decision_review_value(),
        "transform": policy_decision_transform_value(),
        "block": policy_decision_block_value(),
        "disabled": policy_decision_block_value(),
    }
    decision = mode_decisions.get(
        str(policy_config.mode or "").lower(), default_decision
    )
    if decision in policy_decision_values():
        return decision
    return policy_decision_block_value()


def _policy_reason_code(policy_config: Any, decision: str) -> str:
    configured_reason = str(policy_config.config.get("reason_code") or "").strip()
    if configured_reason:
        return normalize_reason_code(
            configured_reason, fallback="policy_reason_invalid"
        )
    if decision == policy_decision_allow_value():
        return "policy_allowed"
    if decision == policy_decision_review_value():
        return "policy_requires_review"
    if decision == policy_decision_transform_value():
        return "policy_requires_transform"
    return "policy_blocked"


_SAFE_POLICY_AUDIT_CONTROL_KEYS = frozenset(
    {
        "dry_run",
        "enabled",
        "enforce",
        "limit",
        "max_attempts",
        "max_records",
        "max_score",
        "max_sends",
        "max_tasks",
        "max_writes",
        "min_score",
        "preview_limit",
        "requires_approval",
        "threshold",
        "timeout_seconds",
    }
)


def _safe_policy_audit_config(
    policy_config: Any, *, reason_code: str
) -> dict[str, Any]:
    """Project policy config into a small, non-sensitive durable audit summary."""
    raw_config = policy_config.config if isinstance(policy_config.config, dict) else {}
    summary: dict[str, Any] = {}
    if "reason_code" in raw_config:
        summary["reason_code"] = reason_code
    for key in _SAFE_POLICY_AUDIT_CONTROL_KEYS:
        value = raw_config.get(key)
        if type(value) in {bool, int, float}:
            summary[key] = value
    return summary


def record_policy_decision(
    *,
    organization: Any,
    engine_key: str,
    policy_key: str,
    decision: str,
    run: EngineRun | None = None,
    step: EngineRunStep | None = None,
    policy_category: str = "",
    reason_code: str = "",
    input_summary: Mapping[str, Any] | None = None,
    output_summary: Mapping[str, Any] | None = None,
    evidence: list[Any] | None = None,
    decided_by: str = "platform_policy",
) -> PolicyDecision:
    """Persist a policy decision and link it into the engine event stream."""

    normalized_reason_code = normalize_reason_code(
        reason_code,
        fallback="policy_reason_invalid",
    )
    policy_decision = create_policy_decision(
        organization=organization,
        run=run,
        step=step,
        engine_key=engine_key,
        policy_key=policy_key,
        policy_category=policy_category,
        decision=decision,
        reason_code=normalized_reason_code,
        input_summary=dict(input_summary or {}),
        output_summary=dict(output_summary or {}),
        evidence=list(evidence or []),
        decided_by=decided_by,
    )
    if run is not None:
        create_engine_event(
            run=run,
            step=step,
            event_type="policy_decision_recorded",
            severity=(
                engine_event_blocker_severity()
                if decision == policy_decision_block_value()
                else engine_event_info_severity()
            ),
            message=f"{policy_key}: {decision}",
            policy_decision_id=str(policy_decision.id),
            payload={
                "policy_key": policy_key,
                "decision": decision,
                "reason_code": normalized_reason_code,
            },
        )
        if decision == policy_decision_block_value():
            create_alert_event(
                organization=organization,
                run=run,
                engine_key=engine_key,
                module_key=step.module_key if step else "",
                category="policy_blocked",
                severity=alert_warning_severity(),
                title=f"{policy_key} blocked",
                message=normalized_reason_code,
                payload={
                    "policy_decision_id": str(policy_decision.id),
                    "policy_key": policy_key,
                    "policy_category": policy_category,
                    "decision": decision,
                    "reason_code": normalized_reason_code,
                    "decided_by": decided_by,
                },
            )
    return policy_decision


def evaluate_policy(
    *,
    organization: Any,
    engine_key: str,
    policy_key: str,
    run: EngineRun | None = None,
    step: EngineRunStep | None = None,
    input_summary: Mapping[str, Any] | None = None,
    default_decision: str = policy_decision_block_value(),
    decided_by: str = "platform_policy",
) -> PolicyDecision:
    """Resolve active policy config, fail closed, and persist the decision."""

    architecture = get_architecture()
    policy_contract = architecture.policies.get(policy_key)
    policy_config = active_policy_configuration_row(
        organization=organization,
        engine_key=engine_key,
        policy_key=policy_key,
    )

    if policy_config is None:
        return record_policy_decision(
            organization=organization,
            run=run,
            step=step,
            engine_key=engine_key,
            policy_key=policy_key,
            policy_category=policy_contract.category if policy_contract else "",
            decision=policy_decision_block_value(),
            reason_code="missing_active_policy_configuration",
            input_summary=input_summary,
            output_summary={
                "configured": False,
                "contract_status": (
                    policy_contract.status if policy_contract else "missing"
                ),
            },
            decided_by=decided_by,
        )

    decision = _policy_decision_from_configuration(
        policy_config, default_decision=default_decision
    )
    reason_code = _policy_reason_code(policy_config, decision)
    output_config = _safe_policy_audit_config(policy_config, reason_code=reason_code)
    return record_policy_decision(
        organization=organization,
        run=run,
        step=step,
        engine_key=engine_key,
        policy_key=policy_key,
        policy_category=policy_config.policy_category
        or (policy_contract.category if policy_contract else ""),
        decision=decision,
        reason_code=reason_code,
        input_summary=input_summary,
        output_summary={
            "configured": True,
            "configuration_id": str(policy_config.id),
            "policy_key": policy_config.policy_key,
            "version": policy_config.version,
            "mode": policy_config.mode,
            "status": policy_config.status,
            "decision": decision,
            "config": output_config,
        },
        evidence=[
            {
                "type": "policy_configuration",
                "id": str(policy_config.id),
                "version": policy_config.version,
            }
        ],
        decided_by=decided_by,
    )


def evaluate_capacity_request(
    *,
    organization: Any,
    engine_key: str,
    budget_key: str = "default",
    run: EngineRun | None = None,
    step: EngineRunStep | None = None,
    requested: Mapping[str, Any] | None = None,
    decided_by: str = "capacity_control",
) -> PolicyDecision:
    """Open the capacity transaction on the alias the statements will use.

    D22. This carried a BARE ``@transaction.atomic``, which always opens on
    ``DEFAULT_DB_ALIAS``. The body's first statement takes a
    ``select_for_update()`` on ``users.Organization``, and ``users`` is ROUTED --
    ``tenancy.routers.PINNED_APP_LABELS`` does not pin ``users``. So under a
    bound dedicated tenant the router sent that lock to the tenant alias while
    the transaction was open on ``default``, and because Django tracks
    ``in_atomic_block`` PER CONNECTION ALIAS the tenant connection was still in
    autocommit: ``TransactionManagementError: select_for_update cannot be used
    outside of a transaction``.

    That error never reached an operator. ``capabilities.py`` converts it to
    ``CapabilityAccessDenied('capacity policy denied
    approvals.approval_queue:write')`` and ``sequences.tasks`` flattens that to
    the generic ``approval_routing_failed``, after which
    ``generate_content_proposal`` still returns ``success: True`` with
    ``approval_assignment_id`` unset. Content proposals were written and never
    routed, so drafts silently stopped reaching the Approvals queue for every
    dedicated tenant while shared-tier organizations were unaffected --
    ``Organization`` resolves to ``default`` there, so nothing disagreed.

    A DECORATOR CANNOT EXPRESS THIS. ``@transaction.atomic(using=...)``
    evaluates its argument once at import time, and the correct alias is only
    known per call. Hence the split: this wrapper resolves the alias through the
    sanctioned accessor and owns the transaction, and the whole of the previous
    body runs inside it, unchanged and un-reindented. The full body must stay
    inside -- narrowing the atomic to the ``select_for_update`` alone would let
    the ``PolicyDecision`` write land outside the transaction that holds the
    lock.

    The signature is deliberately unchanged and adds no ``using=`` parameter:
    six production call sites pass these keywords and none supplies an alias, so
    a new required-or-defaulted parameter would break them. Residency stays this
    function's own business, resolved internally -- the same shape
    ``create_engine_event`` below already uses.
    """

    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        # First statement of this owned atomic: bind ``app.org_id`` for the
        # organization before the lock and the budget read inside the callee
        # (see ``bind_organization_in_current_transaction`` for why a unit is not the right binder here).
        bind_organization_in_current_transaction(organization, using=using)
        return _evaluate_capacity_request_locked(
            organization=organization,
            engine_key=engine_key,
            budget_key=budget_key,
            run=run,
            step=step,
            requested=requested,
            decided_by=decided_by,
        )


def _evaluate_capacity_request_locked(
    *,
    organization: Any,
    engine_key: str,
    budget_key: str = "default",
    run: EngineRun | None = None,
    step: EngineRunStep | None = None,
    requested: Mapping[str, Any] | None = None,
    decided_by: str = "capacity_control",
) -> PolicyDecision:
    """Evaluate capacity against the active budget and persist the decision."""

    # FOR NO KEY UPDATE (campaign crm-io-lock-contention, S4 item 1, F1). Capacity
    # decisions still exclude each other and every UPDATE of the organization
    # row. A FOR UPDATE here also blocked every foreign-key INSERT in the
    # organization; that only ordered the running-run count before or after an
    # insert, it never refused one, so no decision relies on it. Under a manual
    # draft this runs while the draft holds the sender mutex, and the wait for
    # an insert transaction that then waited for that mutex was a deadlock.
    organization = (
        type(organization).objects.select_for_update(no_key=True).get(pk=organization.pk)
    )
    requested_payload = dict(requested or {})
    budget = active_capacity_budget_row(
        organization=organization,
        engine_key=engine_key,
        budget_key=budget_key,
    )

    if budget is None:
        return create_policy_decision(
            organization=organization,
            run=run,
            step=step,
            engine_key=engine_key,
            policy_key=f"capacity_{budget_key}",
            policy_category="capacity",
            decision=policy_decision_block_value(),
            reason_code="missing_active_capacity_budget",
            input_summary=requested_payload,
            output_summary={"configured": False, "budget_key": budget_key},
            decided_by=decided_by,
        )

    running_count = running_engine_run_count(
        organization=organization,
        engine_key=engine_key,
        exclude_run=run,
    )
    per_request_limits = {
        "concurrent_runs": budget.max_concurrent_runs,
        "ready_records": budget.max_ready_records_per_run,
        "crm_writes": budget.max_crm_writes_per_run,
    }
    daily_limits = {
        "sends": budget.max_sends_per_day,
        "rep_tasks": budget.max_rep_tasks_per_day,
    }
    daily_crm_write_limit = _capacity_config_limit(budget, "max_crm_writes_per_day")
    if daily_crm_write_limit:
        daily_limits["crm_writes"] = daily_crm_write_limit
    requested_keys = set(per_request_limits) | set(daily_limits)
    limits = {**per_request_limits, **daily_limits}
    requested_counts = {
        key: _positive_int(requested_payload.get(key, 0)) for key in requested_keys
    }
    if requested_payload.get("new_run"):
        requested_counts["concurrent_runs"] = running_count + 1

    exceeded = {
        key: {"requested": requested_counts[key], "limit": limit}
        for key, limit in per_request_limits.items()
        if limit and requested_counts[key] > limit
    }
    daily_usage = capacity_usage_today(
        organization=organization,
        engine_key=engine_key,
        budget_key=budget_key,
        exclude_run=run,
        keys=daily_limits.keys(),
    )
    daily_requested_totals = {
        key: daily_usage.get(key, 0) + requested_counts.get(key, 0)
        for key in daily_limits
    }
    exceeded.update(
        {
            key: {
                "requested": daily_requested_totals[key],
                "limit": limit,
                "used_today": daily_usage.get(key, 0),
                "requested_now": requested_counts.get(key, 0),
            }
            for key, limit in daily_limits.items()
            if limit and daily_requested_totals[key] > limit
        }
    )
    decision = (
        policy_decision_transform_value() if exceeded else policy_decision_allow_value()
    )
    reason_code = "capacity_throttled" if exceeded else "capacity_available"
    return create_policy_decision(
        organization=organization,
        run=run,
        step=step,
        engine_key=engine_key,
        policy_key=f"capacity_{budget_key}",
        policy_category="capacity",
        decision=decision,
        reason_code=reason_code,
        input_summary={
            "requested": requested_payload,
            "running_count_excluding_current_run": running_count,
        },
        output_summary={
            "configured": True,
            "budget_id": str(budget.id),
            "version": budget.version,
            "limits": limits,
            "requested_counts": requested_counts,
            "daily_usage_before": daily_usage,
            "daily_requested_totals": daily_requested_totals,
            "exceeded": exceeded,
        },
        evidence=[
            {
                "type": "capacity_budget",
                "id": str(budget.id),
                "version": budget.version,
            }
        ],
        decided_by=decided_by,
    )


def configuration_audit_resource_types() -> tuple[str, ...]:
    """Return every supported configuration audit resource type."""

    return tuple(str(value) for value in ConfigurationAuditEvent.ResourceType.values)


def configuration_audit_feature_flag_resource_type() -> str:
    """Return the configuration audit resource type for feature flags."""

    return str(ConfigurationAuditEvent.ResourceType.FEATURE_FLAG)


def configuration_audit_policy_configuration_resource_type() -> str:
    """Return the configuration audit resource type for policy configurations."""

    return str(ConfigurationAuditEvent.ResourceType.POLICY_CONFIGURATION)


def configuration_audit_capacity_budget_resource_type() -> str:
    """Return the configuration audit resource type for capacity budgets."""

    return str(ConfigurationAuditEvent.ResourceType.CAPACITY_BUDGET)


def configuration_audit_integration_field_mapping_resource_type() -> str:
    """Return the configuration audit resource type for integration field mappings."""

    return str(ConfigurationAuditEvent.ResourceType.INTEGRATION_FIELD_MAPPING)


def configuration_audit_integration_provider_setting_resource_type() -> str:
    """Return the configuration audit resource type for integration provider settings."""

    return str(ConfigurationAuditEvent.ResourceType.INTEGRATION_PROVIDER_SETTING)


def configuration_audit_module_enablement_resource_type() -> str:
    """Return the configuration audit resource type for module enablements."""

    return str(ConfigurationAuditEvent.ResourceType.MODULE_ENABLEMENT)


def configuration_audit_engine_enablement_resource_type() -> str:
    """Return the configuration audit resource type for engine enablements."""

    return str(ConfigurationAuditEvent.ResourceType.ENGINE_ENABLEMENT)


def policy_configuration_active_status() -> str:
    """Return the status value for active policy configuration rows."""

    return str(PolicyConfiguration.Status.ACTIVE)


def is_module_enablement_resource(resource: Any) -> bool:
    """Return whether resource is a ModuleEnablement row."""

    return isinstance(resource, ModuleEnablement)


def is_engine_enablement_resource(resource: Any) -> bool:
    """Return whether resource is an EngineEnablement row."""

    return isinstance(resource, EngineEnablement)


def is_capacity_budget_resource(resource: Any) -> bool:
    """Return whether resource is a CapacityBudget row."""

    return isinstance(resource, CapacityBudget)


def is_policy_configuration_resource(resource: Any) -> bool:
    """Return whether resource is a PolicyConfiguration row."""

    return isinstance(resource, PolicyConfiguration)


def policy_configuration_target_key(resource: Any) -> str:
    """Return the stable audit target key for a PolicyConfiguration row."""

    return (
        f"{getattr(resource, 'engine_key', '')}:"
        f"{getattr(resource, 'policy_key', '')}:"
        f"v{getattr(resource, 'version', '')}"
    )


def ensure_module_enablement(
    *,
    organization: Any,
    module_key: str,
    defaults: Mapping[str, Any],
) -> ModuleEnablement:
    # SIBLING RESIDENCY GUARD (round-6 finding 2): same rule as every bound
    # writer in this file -- the routing context must name this organization
    # before the statement runs. The provisioning and overview callers reach
    # this write tokenless on the shared connection (the recorded pass), so
    # the guard only refuses the confused-deputy token shapes.
    enablement, _ = ModuleEnablement.objects.get_or_create(
        organization=organization,
        module_key=module_key,
        defaults=dict(defaults),
    )
    return enablement


def ensure_engine_enablement(
    *,
    organization: Any,
    engine_key: str,
    defaults: Mapping[str, Any],
) -> EngineEnablement:
    # SIBLING RESIDENCY GUARD (round-6 finding 2): same rule as
    # ``ensure_module_enablement`` directly above.
    enablement, _ = EngineEnablement.objects.get_or_create(
        organization=organization,
        engine_key=engine_key,
        defaults=dict(defaults),
    )
    return enablement


def create_engine_run(
    *,
    organization: Any,
    engine_key: str,
    runtime_key: str,
    safety_mode: str,
    initiated_by: Any = None,
    context_profile_id: str = "",
    source_contract_key: str = "",
    subject_id: str = "",
    admission_key: str = "",
    request_hash: str = "",
    metadata: Mapping[str, Any] | None = None,
    started_at: Any = None,
) -> EngineRun:
    # Single chokepoint for RUNNING rows (both start_engine_run and
    # admit_engine_run land here), so stamping the lease once here covers every
    # run the runtime creates.
    #
    # SIBLING RESIDENCY GUARD (round-6 finding 2): every named caller
    # (start_engine_run, admit_engine_run, ensure_engine_runtime_context)
    # already binds ``app.org_id`` on the routing alias before this write, so
    # the guard's registered-alias leg passes for them and only the
    # confused-deputy token shapes refuse.
    return EngineRun.objects.create(
        organization=organization,
        engine_key=engine_key,
        runtime_key=runtime_key,
        status=EngineRun.Status.RUNNING,
        safety_mode=safety_mode,
        initiated_by=initiated_by,
        context_profile_id=context_profile_id,
        source_contract_key=source_contract_key,
        subject_id=subject_id,
        admission_key=admission_key,
        request_hash=request_hash,
        metadata=dict(metadata or {}),
        started_at=started_at,
        lease_expires_at=next_lease_expiry(),
    )


def upsert_engine_step(
    *,
    run: EngineRun,
    step_key: str,
    defaults: Mapping[str, Any],
) -> EngineRunStep:
    # SIBLING RESIDENCY GUARD (round-6 finding 2): the write belongs to the
    # run's organization. The RAW ``run.organization_id`` is passed -- the
    # relation attribute would lazy-load ``users.Organization`` inside the
    # guard, itself an org-scoped statement (same ruling as
    # ``create_engine_event``).
    step, _ = EngineRunStep.objects.update_or_create(
        run=run,
        step_key=step_key,
        defaults=dict(defaults),
    )
    return step


def reusable_engine_run(
    *,
    organization: Any,
    engine_key: str,
    subject_id: str = "",
    source_contract_key: str = "",
) -> EngineRun | None:
    query = EngineRun.objects.filter(
        organization=organization,
        engine_key=engine_key,
        status__in=(EngineRun.Status.CREATED, EngineRun.Status.RUNNING),
    ).order_by("-created_at")
    if subject_id:
        query = query.filter(subject_id=subject_id)
    if source_contract_key:
        query = query.filter(source_contract_key=source_contract_key)
    return query.first()


def engine_step_by_key(
    *,
    organization: Any,
    run: EngineRun,
    step_key: str,
) -> EngineRunStep | None:
    return EngineRunStep.objects.filter(
        organization=organization,
        run=run,
        step_key=step_key,
    ).first()


def engine_runtime_lineage(
    *,
    organization: Any,
    engine_key: str,
    run_id: str = "",
    step_id: str = "",
    metadata_filters: Mapping[str, Any] | None = None,
    step_key: str = "",
) -> tuple[EngineRun | None, EngineRunStep | None]:
    # THE TWO BINDS THIS LEAF NOW OWNS, AND WHY IT OWNS THEM (campaign
    # routed-access-binds slice-4). The reads below are org-scoped
    # fail-closed tables, so an unbound caller reads ZERO ROWS silently -- the
    # measured staging marker population named this exact site
    # (``runtime_event_store.engine_runtime_lineage``, EngineRun and
    # EngineRunStep, 14 days to 2026-11-06). Every named caller binds the GUC
    # on its own leg today (the rr06 unit since #3520, the research stage legs
    # under their own unit, the integrations delivery legs likewise), but a
    # leaf reached from a new caller without its own unit is the shape that
    # produced this population, so the leaf binds itself:
    #
    # * ``tenant_database_unit_if_unbound`` binds the GUC with the
    #   connection-keyed passthrough: a caller that already holds a live bind
    #   for this organization passes through with no second bind, a live bind
    #   for another organization refuses, and no live bind opens one short
    #   unit. The alias is the accessor's answer, so the atomic and the GUC
    #   share it.
    with tenant_database_unit_if_unbound(
        organization_identity(organization),
        using=current_tenant_db_alias(),
    ):
        return _engine_runtime_lineage_rows(
            organization=organization,
            engine_key=engine_key,
            run_id=run_id,
            step_id=step_id,
            metadata_filters=metadata_filters,
            step_key=step_key,
        )


def _engine_runtime_lineage_rows(
    *,
    organization: Any,
    engine_key: str,
    run_id: str,
    step_id: str,
    metadata_filters: Mapping[str, Any] | None,
    step_key: str,
) -> tuple[EngineRun | None, EngineRunStep | None]:
    run = None
    step = None
    if run_id:
        run = EngineRun.objects.filter(
            id=run_id,
            organization=organization,
            engine_key=engine_key,
        ).first()
    if step_id:
        step_query = EngineRunStep.objects.filter(id=step_id, organization=organization)
        if run is not None:
            step_query = step_query.filter(run=run)
        step = step_query.first()
        if run is None and step is not None:
            run = step.run
    if run is None:
        run_query = EngineRun.objects.filter(
            organization=organization, engine_key=engine_key
        )
        for key, value in dict(metadata_filters or {}).items():
            if value in {None, ""}:
                continue
            run_query = run_query.filter(**{f"metadata__{key}": str(value)})
        run = run_query.order_by("-created_at").first()
    if run is not None and step is None and step_key:
        step = (
            EngineRunStep.objects.filter(
                organization=organization,
                run=run,
                step_key=step_key,
            )
            .order_by("-created_at")
            .first()
        )
    return run, step


def engine_step_with_run(*, organization: Any, step_id: str) -> EngineRunStep | None:
    return (
        EngineRunStep.objects.select_related("run")
        .filter(id=step_id, organization=organization)
        .first()
    )


def engine_run_for_approval_ids(
    *,
    organization: Any,
    assignment_id: str,
    proposal_id: str,
) -> EngineRun | None:
    return (
        EngineRun.objects.filter(organization=organization)
        .filter(
            Q(metadata__approval_assignment_id=assignment_id)
            | Q(metadata__content_proposal_id=proposal_id)
            | Q(subject_id=proposal_id)
        )
        .order_by("-created_at")
        .first()
    )


def create_engine_event(
    *,
    run: EngineRun,
    step: EngineRunStep | None = None,
    event_type: str,
    severity: str,
    message: str,
    agent_trace_id: str = "",
    policy_decision_id: str = "",
    data_movement_event_id: str = "",
    approval_decision_id: str = "",
    integration_readback_id: str = "",
    payload: Mapping[str, Any] | None = None,
    value_delta: Mapping[str, Any] | None = None,
) -> EngineEvent:
    # SIBLING RESIDENCY GUARD (round-5 finding 3): the engine event's own
    # organization, not the caller's routing context, decides the write. The
    # raw ``run.organization_id`` is passed -- the relation attribute would
    # lazy-load ``users.Organization`` inside the guard, itself an org-scoped
    # statement.
    # BOUND LEAF (live-tripwire ledger row 138). D22 DR1 (27)+(56)(g) left this
    # function UNDECORATED with the bind responsibility on the CALLER's atomic;
    # that ruling is REVERSED for this one site, deliberately. The caller class
    # the ruling did not account for is the SEGMENTED worker: the capacitor
    # tasks (``capacitor/tasks.py`` ``run_capacitor_nightly_allocation`` and
    # ``complete_capacitor_confirmation``) run each database step inside a short
    # ``_capacitor_organization_scope`` leg, and the capability door call that
    # emits these events runs BETWEEN legs with nothing held — the segmented
    # close (``command_center/capabilities.py`` transaction_stack close) commits
    # the claim atomic and discards the transaction-local bind BEFORE the
    # handler runs, so no caller-side bind can survive to this write. On
    # 2026-10-22 both capacitor tasks refused pre-statement under
    # ``TENANT_ORG_READ_TRIPWIRE=refuse`` (ledger row 138, caller-class-wide).
    # The connection-keyed leg binds inside a caller-owned atomic and opens its
    # own only when none exists, which is exactly the between-legs door shape;
    # ``record_capability_access``, the success audit and the receipt recorder
    # all route through here, so one leg covers every arm. The signature stays
    # unchanged: a ``using=`` parameter would raise ``TypeError`` at the
    # undeclared direct caller ``integrations/capabilities.py:256`` at
    # flag-off, so the alias is still derived INTERNALLY — by the leg. The leg
    # binds on the RAW ``run.organization_id``: the ``run.organization``
    # relation attribute would lazy-load ``users.Organization`` while the leg
    # evaluates its argument, itself an org-scoped statement under the refusing
    # tripwire (same ruling as ``candidate_write_events_for_readback``).
    with bound_organization_leg(run.organization_id) as leg_alias:
        return EngineEvent.objects.using(leg_alias).create(
            organization=run.organization,
            run=run,
            step=step,
            event_type=event_type,
            severity=severity,
            message=message,
            agent_trace_id=agent_trace_id,
            policy_decision_id=policy_decision_id,
            data_movement_event_id=data_movement_event_id,
            approval_decision_id=approval_decision_id,
            integration_readback_id=integration_readback_id,
            payload=dict(payload or {}),
            value_delta=dict(value_delta or {}),
        )


def create_data_movement_event(
    *,
    organization: Any,
    run: EngineRun | None,
    step: EngineRunStep | None,
    engine_key: str,
    provider_key: str,
    object_type: str,
    operation: str,
    status: str,
    mode: str,
    idempotency_key: str,
    payload_hash: str,
    lineage_ids: Sequence[Any],
    safe_preview: Mapping[str, Any],
    blocked_reason: str = "",
) -> DataMovementEvent:
    # SIBLING RESIDENCY GUARD (round-5 finding 3): same rule as every bound
    # writer in this file -- the routing context must name this organization
    # before the statement runs.
    # BOUND LEAF. Four non-test callers reach this write, and several -- the
    # integration capability door, ``crm_passthrough``'s receipts -- own a
    # plain atomic that carries no bind. ``runtime_event_store``'s own
    # ``bind_organization_in_current_transaction`` cannot serve them: it
    # requires the caller to have bound already. The connection-keyed leg binds
    # inside a caller-owned atomic and opens its own only when none exists, so
    # the movement row always lands under a live ``app.org_id``.
    with bound_organization_leg(organization):
        return DataMovementEvent.objects.create(
            organization=organization,
            run=run,
            step=step,
            engine_key=engine_key,
            provider_key=provider_key,
            object_type=object_type,
            operation=operation,
            status=status,
            mode=mode,
            idempotency_key=idempotency_key,
            payload_hash=payload_hash,
            lineage_ids=list(lineage_ids),
            safe_preview=dict(safe_preview),
            blocked_reason=blocked_reason,
        )


def get_data_movement_event_for_organization(
    *,
    organization: Any,
    event_id: Any,
) -> DataMovementEvent:
    # BOUND LEAF. The views and the integration read-back paths reach this read
    # with no live bind of their own, so the row was fetched under an empty
    # ``app.org_id`` and the fail-closed policy matched nothing.
    with bound_organization_leg(organization):
        return DataMovementEvent.objects.get(organization=organization, id=event_id)


def find_data_movement_event(
    *,
    organization: Any,
    engine_key: str,
    provider_key: str,
    idempotency_key: str,
) -> DataMovementEvent | None:
    # BOUND LEAF. The research stage CRM-fact arm and the integration service
    # layer reach this read from inside their own plain ``transaction.atomic``
    # with no live bind, so the latest movement was invisible under the
    # fail-closed policy. The connection-keyed leg binds inside a caller-owned
    # atomic and opens its own only when none exists. The queryset evaluates
    # INSIDE the leg: a lazily returned queryset would evaluate unbound after
    # the leg exits.
    with bound_organization_leg(organization):
        return (
            DataMovementEvent.objects.filter(
                organization=organization,
                engine_key=str(engine_key or "").strip(),
                provider_key=str(provider_key or "").strip(),
                idempotency_key=str(idempotency_key or "").strip(),
            )
            .order_by("-created_at")
            .first()
        )


def _require_caller_owned_atomic(*, using: str) -> None:
    """Refuse a lock caller that owns no transaction (DEFECT 2, queue row 688).

    Both lock helpers below take ``SELECT ... FOR UPDATE`` rows. The
    connection-keyed leg opens its OWN ``transaction.atomic`` when the caller
    holds none, so a lock taken that way is RELEASED at leg exit and covers
    nothing the caller does afterwards -- a silently useless lock. Both
    production callers own an ambient atomic, so refusing the caller without
    one is behavior-preserving everywhere live.

    The alias is resolved by the CALLER of this helper, ONCE, and the same
    alias is handed to the leg as ``using``: ``_complete_event``'s atomic names
    ``movement._state.db`` while the leg resolves
    ``current_tenant_db_alias()``, so an ``in_atomic_block`` read on any
    other alias's connection would silently read the wrong flag.
    """

    if not connections[using].in_atomic_block:
        raise transaction.TransactionManagementError(
            "lock_integration_read_receipts and lock_data_movement_event "
            "require a caller-owned transaction: without one the leg opens "
            "its own atomic and releases the FOR UPDATE lock at leg exit, so "
            f"the lock would cover nothing (alias {using!r})"
        )


def lock_integration_read_receipts(
    *,
    organization: Any,
    idempotency_key: str,
    limit: int = 2,
) -> tuple[DataMovementEvent, ...]:
    """Lock bounded organization-scoped receipts for effect-once admission."""

    # BOUND LEAF (live-tripwire ledger row 256): the research stage's
    # effect-once receipt admission owns a plain ``transaction.atomic`` with no
    # bind, so this FOR UPDATE lock refused pre-statement under
    # ``TENANT_ORG_READ_TRIPWIRE=refuse`` even though the organization was in
    # the filter -- the fail-closed policy reads the ``app.org_id`` GUC, not
    # the WHERE clause. The connection-keyed leg binds inside the caller's
    # atomic and clears on exit, so the caller's later statements read exactly
    # as they did before this leg ran. A caller that needs the lock held must
    # own its atomic: with none open the leg would take the lock inside its
    # OWN atomic and release it at leg exit, so the GUARD below refuses that
    # caller with ``TransactionManagementError`` before the leg, naming the
    # caller-owned-transaction contract. Both production callers own one.
    # The GUARD sits AFTER the blank-key fast path: a blank key has no row to
    # lock and keeps answering the empty tuple with no transaction demanded.
    normalized_key = str(idempotency_key or "").strip()
    if not normalized_key:
        return ()
    bounded_limit = max(1, min(int(limit), 2))
    lock_alias = current_tenant_db_alias()
    _require_caller_owned_atomic(using=lock_alias)
    with bound_organization_leg(organization, using=lock_alias):
        return tuple(
            DataMovementEvent.objects.select_for_update()
            .filter(
                organization=organization,
                operation=data_movement_read_operation(),
                idempotency_key=normalized_key,
            )
            .order_by("created_at", "id")[:bounded_limit]
        )


def lock_data_movement_event(
    *,
    organization_id: Any,
    event_id: Any,
) -> DataMovementEvent:
    """Lock one organization-owned movement for authoritative completion."""

    # BOUND LEAF. The caller (``research_retrieval_effects._complete_event``)
    # owns ``transaction.atomic(using=movement._state.db)`` while this leg
    # resolves the alias through ``current_tenant_db_alias()``; the two agree
    # because the routed alias resolves to the connection the movement row was
    # read on, and the org-bind test arm covers the lock on that same alias so
    # an alias disagreement fails in test, not on staging. The raw
    # ``organization_id`` binds directly: ``organization_identity`` accepts a
    # UUID identifier. Same caller-owned-transaction contract as
    # ``lock_integration_read_receipts``: the GUARD below (alias resolved
    # ONCE, the same alias handed to the leg) refuses a caller without an
    # atomic, because the leg would otherwise release the lock at its exit.
    lock_alias = current_tenant_db_alias()
    _require_caller_owned_atomic(using=lock_alias)
    with bound_organization_leg(organization_id, using=lock_alias):
        return DataMovementEvent.objects.select_for_update().get(
            id=event_id,
            organization_id=organization_id,
        )


def data_movement_evidence_rows(
    *,
    organization: Any,
    event_ids: Sequence[Any],
    limit: int,
) -> tuple[dict[str, Any], ...]:
    """Return the content-safe movement projection used by proof capabilities."""

    # BOUND LEAF. The research proof capabilities reach this projection with no
    # live bind of their own. The projection iterates INSIDE the leg.
    bounded_limit = max(1, min(int(limit), 25))
    with bound_organization_leg(organization):
        rows = DataMovementEvent.objects.filter(
            organization=organization,
            id__in=tuple(event_ids),
        ).order_by("-created_at")[:bounded_limit]
        return tuple(
            {
                "id": str(event.id),
                "kind": "data_movement_event",
                "status": event.status,
                "operation": event.operation,
                "mode": event.mode,
                "provider_key": event.provider_key,
                "object_type": event.object_type,
            }
            for event in rows
        )


def create_configuration_audit_event(
    *,
    organization: Any,
    resource_type: str,
    resource_id: str,
    action: str,
    surface_key: str,
    action_key: str,
    engine_key: str,
    module_key: str,
    provider_key: str,
    target_key: str,
    actor: Any = None,
    request_path: str = "",
    payload_preview: Mapping[str, Any] | None = None,
) -> ConfigurationAuditEvent:
    # SIBLING RESIDENCY GUARD (round-5 finding 3): same rule as every bound
    # writer in this file.
    # BOUND LEAF. Eight callers across the Command Center services, the
    # capability door and the research and integration editors append this
    # receipt, and none of them owns a bind for the leaf. The connection-keyed
    # leg covers every caller.
    with bound_organization_leg(organization):
        return ConfigurationAuditEvent.objects.create(
            organization=organization,
            resource_type=resource_type,
            resource_id=resource_id,
            action=action,
            surface_key=surface_key,
            action_key=action_key,
            engine_key=engine_key,
            module_key=module_key,
            provider_key=provider_key,
            target_key=target_key,
            actor=actor,
            request_path=request_path,
            payload_preview=dict(payload_preview or {}),
        )


def ensure_capacity_budget_row(
    *,
    organization: Any,
    engine_key: str,
    budget_key: str,
    defaults: Mapping[str, Any],
) -> CapacityBudget:
    # SIBLING RESIDENCY GUARD (round-6 finding 2): same rule as every bound
    # writer in this file. The bootstrap callers reach this write tokenless on
    # the shared connection (the recorded pass).
    budget, _ = CapacityBudget.objects.update_or_create(
        organization=organization,
        engine_key=engine_key,
        budget_key=budget_key,
        defaults=dict(defaults),
    )
    return budget


class PolicyConfigurationAmbiguous(RuntimeError):
    """More than one policy configuration row matches a bootstrap lookup.

    ``ensure_policy_configuration_row`` looks up three fields while
    ``PolicyConfiguration``'s unique constraint spans four (``organization``,
    ``engine_key``, ``policy_key``, ``version`` — see ``models.py``), so an
    operator-created second version makes the lookup non-unique and Django
    raises a bare ``MultipleObjectsReturned`` naming neither the tenant nor the
    policy. This is that failure, typed and legible: it names the triple and the
    versions found, and carries a stable ``reason_code`` for logs.

    It is raised only at two or more rows. Behaviour at zero rows (create) and
    at one row (update in place) is unchanged.
    """

    reason_code = "policy_configuration_ambiguous"

    def __init__(self, *, engine_key: str, policy_key: str, versions: Sequence[int]):
        self.engine_key = str(engine_key)
        self.policy_key = str(policy_key)
        self.versions = tuple(int(value) for value in versions)
        super().__init__(
            f"{len(self.versions)} policy configuration rows match "
            f"engine_key={self.engine_key!r} policy_key={self.policy_key!r} "
            f"(versions {', '.join(str(value) for value in self.versions)}). "
            "This helper resolves a single row and will not guess which version "
            "to rewrite; select the intended version deliberately."
        )


def ensure_policy_configuration_row(
    *,
    organization: Any,
    engine_key: str,
    policy_key: str,
    defaults: Mapping[str, Any],
) -> PolicyConfiguration:
    # SIBLING RESIDENCY GUARD (round-6 finding 2): same rule as every bound
    # writer in this file -- the guard precedes the version lookup as well, so
    # the ambiguous-version probe never runs under a foreign routing context.
    versions = list(
        PolicyConfiguration.objects.filter(
            organization=organization,
            engine_key=engine_key,
            policy_key=policy_key,
        )
        .order_by("version")
        .values_list("version", flat=True)
    )
    if len(versions) > 1:
        raise PolicyConfigurationAmbiguous(
            engine_key=engine_key,
            policy_key=policy_key,
            versions=versions,
        )

    try:
        policy, _ = PolicyConfiguration.objects.update_or_create(
            organization=organization,
            engine_key=engine_key,
            policy_key=policy_key,
            defaults=dict(defaults),
        )
    except PolicyConfiguration.MultipleObjectsReturned as exc:
        # A concurrent writer inserted a second version between the check above
        # and the lookup inside update_or_create. Same refusal, same reason
        # code — the race must not degrade back to the opaque error.
        raise PolicyConfigurationAmbiguous(
            engine_key=engine_key,
            policy_key=policy_key,
            versions=list(
                PolicyConfiguration.objects.filter(
                    organization=organization,
                    engine_key=engine_key,
                    policy_key=policy_key,
                )
                .order_by("version")
                .values_list("version", flat=True)
            ),
        ) from exc
    return policy


def create_policy_decision(
    *,
    organization: Any,
    run: EngineRun | None,
    step: EngineRunStep | None,
    engine_key: str,
    policy_key: str,
    policy_category: str,
    decision: str,
    reason_code: str,
    input_summary: Mapping[str, Any] | None = None,
    output_summary: Mapping[str, Any] | None = None,
    evidence: list[Any] | None = None,
    decided_by: str = "platform_policy",
) -> PolicyDecision:
    # BOUND LEAF (live-tripwire ledger row
    # ``command_center.runtime_event_store.create_policy_decision:1544``, class
    # forced_fail_closed, txn=autocommit, /cc/provision, 2026-11-12). The
    # callers span every transaction state: the provisioning readback persists
    # its receipt in autocommit with no bind, the capability door reaches this
    # write between its transaction legs with nothing held (the segmented close
    # commits the claim atomic and discards the transaction-local bind before
    # the handler runs), and ``_evaluate_capacity_request_locked`` runs inside
    # ``evaluate_capacity_request``'s live-bound atomic. The connection-keyed
    # leg is the one shape that serves all three: passthrough under a live
    # matching bind, bind-and-clear inside a caller's plain atomic, and its own
    # unit when the caller owns none. ``record_policy_decision`` and the
    # capacity/door arms all route through here, so one leg covers every arm.
    #
    # THE RESIDENCY GUARD IS LOCAL AND PRECEDES EVERY STATEMENT -- see
    # ``assert_published_token_matches`` for its three legs and the recorded
    # pass for the locally unknowable tier. No roster resolve on this path:
    # the capacity alias arms pin control-plane-free operation, and the atomic
    # that reaches this write holds a ``SELECT FOR UPDATE`` for its whole body.
    # The INSERT is pinned to the alias the leg yields -- the accessor's own
    # answer -- so the caller's atomic, the GUC and the statement share one
    # alias even when the router would consult a token the caller has cleared.
    with bound_organization_leg(organization) as leg_alias:
        return PolicyDecision.objects.using(leg_alias).create(
            organization=organization,
            run=run,
            step=step,
            engine_key=engine_key,
            policy_key=policy_key,
            policy_category=policy_category,
            decision=decision,
            reason_code=reason_code,
            input_summary=dict(input_summary or {}),
            output_summary=dict(output_summary or {}),
            evidence=list(evidence or []),
            decided_by=decided_by,
        )


def get_policy_decision_for_organization(
    *,
    organization: Any,
    decision_id: Any,
) -> PolicyDecision | None:
    normalized_id = str(decision_id or "").strip()
    if not normalized_id:
        return None
    return PolicyDecision.objects.filter(
        organization=organization, id=normalized_id
    ).first()


def candidate_write_events_for_readback(
    *, readback: DataMovementEvent
) -> list[DataMovementEvent]:
    # BOUND LEAF. The readback path reaches this read with no live bind of its
    # own. Bind on the RAW ``readback.organization_id``: the relation attribute
    # would trigger a lazy ``users.Organization`` read inside the leg, itself
    # an org-scoped statement under the refusing tripwire. The select_related
    # join legs read ``command_center_enginerun`` and
    # ``command_center_enginerunstep`` in the same statement, and one bind
    # covers all three tables.
    with bound_organization_leg(readback.organization_id):
        return list(
            DataMovementEvent.objects.select_related("run", "step")
            .filter(
                organization_id=readback.organization_id,
                provider_key=readback.provider_key,
                engine_key=readback.engine_key,
                operation__in=[
                    DataMovementEvent.Operation.DRY_RUN_WRITE,
                    DataMovementEvent.Operation.WRITE,
                ],
                status=DataMovementEvent.Status.SUCCEEDED,
                run__isnull=False,
            )
            .order_by("-created_at")[:100]
        )
