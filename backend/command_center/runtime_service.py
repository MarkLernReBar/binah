"""Module-facing Command Center runtime lifecycle boundary."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Mapping

from django.db import DEFAULT_DB_ALIAS, transaction
from django.utils import timezone

from task_outbox.authority import (
    AuthorityEffectOutcome,
    AuthorityValidationDenied,
    DeniedAuthorityWork,
    InvalidAuthorityBinding,
    PoisonedAuthorityWork,
    register_denied_authority_handler,
    register_poisoned_authority_handler,
    register_post_effect_authority_finalizer,
    register_pre_effect_authority_validator,
)
from task_outbox.contracts import (
    EngineStageBoundEffectAuthority,
    EngineStagePreEffectAuthorityContext,
    validate_request_hash,
)
from task_outbox.settlement import settle_engine_run_queued_work
from tenancy.connection_manager import current_tenant_db_alias

from .alert_delivery_dispatch import dispatch_alert_deliveries
from .alert_event_store import (
    active_alert_route_for_channel,
    alert_critical_severity,
    alert_delivery_counts,
    alert_error_severity,
    alert_high_severities,
    alert_warning_severity,
    allowed_alert_delivery_channels,
    create_alert_event,
    queued_alert_delivery_status,
    upsert_alert_delivery,
)
from .feature_gate import resolve_feature_gate
from .models import EngineRun, EngineRunStep, PolicyDecision
from .registry import ENGINE_MANIFEST, get_architecture
from .engine_run_lease import next_lease_expiry
from .tenant_binding import bound_organization_leg
from .runtime_event_store import (
    active_capacity_budget_row,
    active_policy_configuration_row,
    bind_organization_in_current_transaction,
    create_engine_event,
    create_engine_run,
    engine_event_blocker_severity,
    engine_event_info_severity,
    engine_event_warning_severity,
    engine_run_blocked_status,
    engine_run_completed_status,
    engine_run_dry_run_safety_mode,
    engine_run_failed_status,
    engine_run_running_status,
    engine_runtime_lineage,
    engine_step_blocked_status,
    engine_step_by_key,
    engine_step_completed_status,
    engine_step_failed_status,
    engine_step_running_status,
    evaluate_capacity_request,
    evaluate_policy,
    policy_decision_allow_value,
    reusable_engine_run,
    upsert_engine_step,
)


class EngineRuntimeAccessDenied(PermissionError):
    """An engine failed a mandatory runtime admission gate."""

    def __init__(self, message: str, *, reason_code: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


class EngineRuntimeAdmissionConflict(ValueError):
    """An idempotency identity was reused for different admitted work."""


class EngineRunAlreadyTerminal(EngineRuntimeAdmissionConflict):
    """A step was started on a run that has already reached a terminal status.

    Subclasses ``EngineRuntimeAdmissionConflict`` deliberately: this is the same
    class of identity conflict (work arriving for a run that no longer accepts
    it), so existing callers that already handle admission conflicts keep
    handling this one, rather than a brand-new exception escaping every
    ``except EngineRuntimeAdmissionConflict`` in the codebase.
    """


#: The statuses ``finish_engine_run`` may write, and past which a run accepts no
#: further step transitions. One definition, so the terminal-ward guard in
#: ``finish_engine_run`` and the RUNNING-ward guards in ``start_engine_step`` /
#: ``ensure_engine_step`` cannot drift into disagreeing about what "finished"
#: means.
ENGINE_RUN_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {
        EngineRun.Status.BLOCKED,
        EngineRun.Status.COMPLETED,
        EngineRun.Status.FAILED,
        EngineRun.Status.CANCELLED,
    }
)


def _claim_run_running_or_refuse(*, run: Any, step_key: str, now) -> None:
    """Move a non-terminal run to RUNNING and renew its lease, or refuse.

    The mirror image of the one-shot terminal guard in ``finish_engine_run``. That
    guard stops a late worker from overwriting a reaped run's terminal status;
    this one stops a late worker from flipping a reaped run back to RUNNING.
    Without it, a worker quiet past the reap horizon that then starts a step would
    re-lease a run whose queued work ``settle_engine_run_queued_work`` had already
    cancelled, and proceed as live against settled work -- the ledger would say
    RUNNING while the work was gone.

    Written as a conditional UPDATE rather than a lock-then-check, following the
    compare-and-swap precedent this field mirrors
    (``task_outbox.celery`` fences lease renewal with
    ``AND lease_expires_at = %s AND lease_expires_at > statement_timestamp()``).
    That keeps the guard lock-free and, critically, keeps it callable from
    ``start_engine_step``, which holds no transaction of its own -- a
    ``select_for_update`` there would need a new atomic wrapping every caller.

    Issued BEFORE the step row is written, so a refused transition leaves no
    orphan step behind, and so the EngineRun-then-EngineRunStep ordering that
    ``ensure_engine_step`` establishes is preserved (renewing after the step lock
    would invert it into an ABBA deadlock).

    ``updated_at`` is set explicitly: ``auto_now`` fires on ``save()``, not on a
    queryset ``update()``.
    """

    using = run._state.db or DEFAULT_DB_ALIAS
    running = engine_run_running_status()
    lease_expires_at = next_lease_expiry(now)
    updated = (
        EngineRun.objects.using(using)
        .filter(pk=run.pk, organization_id=run.organization_id)
        .exclude(status__in=ENGINE_RUN_TERMINAL_STATUSES)
        .update(
            current_step_key=step_key,
            status=running,
            lease_expires_at=lease_expires_at,
            updated_at=now,
        )
    )
    if not updated:
        # Zero rows means terminal (or deleted): either way the run must not be
        # resurrected. Re-read to report the actual status rather than guessing.
        current = (
            EngineRun.objects.using(using)
            .filter(pk=run.pk, organization_id=run.organization_id)
            .values_list("status", flat=True)
            .first()
        )
        raise EngineRunAlreadyTerminal(
            f"engine run {run.pk} is {current or 'missing'} and cannot start step "
            f"{step_key!r}"
        )
    run.current_step_key = step_key
    run.status = running
    run.lease_expires_at = lease_expires_at
    run.updated_at = now


def _is_generated_engine(engine_key: str) -> bool:
    declaration = ENGINE_MANIFEST.engines.get(str(engine_key or "").strip())
    return bool(declaration and declaration.generated)


def require_generated_engine_value_attribution(
    *,
    runtime_contract: Any,
    value_attribution: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate a generated-engine dry run declares its contract value fields.

    Kept here (rather than inlined at the call site in services.py) so the
    ``EngineRuntimeAccessDenied`` raise -- and its literal class name --
    stays inside runtime_service.py's own admission-gate vocabulary.
    """
    attribution = dict(value_attribution or {})
    missing_value_fields = [
        field_name
        for field_name in runtime_contract.value_attribution_fields
        if attribution.get(field_name) in (None, "", 0, False)
    ]
    if missing_value_fields:
        raise EngineRuntimeAccessDenied(
            "generated engine dry-run requires contract value fields: "
            + ", ".join(missing_value_fields),
            reason_code="value_attribution_missing",
        )
    return attribution


def _validate_engine_tenant(
    *,
    organization: Any,
    initiated_by: Any,
    system_actor_reason: str,
) -> None:
    organization_id = getattr(organization, "id", None)
    if organization_id is None:
        raise EngineRuntimeAccessDenied(
            "engine runs require a persisted organization",
            reason_code="tenant_scope_missing",
        )
    if initiated_by is None:
        if not str(system_actor_reason or "").strip():
            raise EngineRuntimeAccessDenied(
                "system engine runs require system_actor_reason",
                reason_code="system_actor_reason_missing",
            )
        return
    actor_organization_id = getattr(getattr(initiated_by, "profile", None), "organization_id", None)
    if actor_organization_id != organization_id:
        raise EngineRuntimeAccessDenied(
            "engine run actor does not belong to organization",
            reason_code="tenant_scope_mismatch",
        )


def _validate_engine_entry_capability(
    *,
    engine_key: str,
    module_key: str,
    capability_key: str,
    capability_action: str,
) -> None:
    if not module_key or not capability_key or not capability_action:
        raise EngineRuntimeAccessDenied(
            "engine runs require a declared entry capability",
            reason_code="entry_capability_missing",
        )
    try:
        validate_engine_step_contract(
            engine_key,
            module_key=module_key,
            capability_key=capability_key,
        )
    except ValueError as exc:
        raise EngineRuntimeAccessDenied(
            str(exc), reason_code="entry_capability_not_declared"
        ) from exc
    module = get_architecture().modules[module_key]
    capability = next(item for item in module.exposed_capabilities if item.key == capability_key)
    if capability_action not in capability.actions:
        raise EngineRuntimeAccessDenied(
            f"Capability '{module_key}.{capability_key}' does not declare "
            f"action '{capability_action}'.",
            reason_code="entry_capability_action_not_declared",
        )


def _engine_capacity_budget_key(engine_key: str) -> str:
    engine = get_architecture().engines[engine_key]
    requirements = tuple(engine.capacity_requirements)
    if not requirements:
        raise EngineRuntimeAccessDenied(
            "generated engine has no capacity requirement",
            reason_code="capacity_requirement_missing",
        )
    budget_key = str(requirements[0].get("budget_key") or "").strip()
    if not budget_key:
        raise EngineRuntimeAccessDenied(
            "generated engine capacity requirement has no budget_key",
            reason_code="capacity_budget_key_missing",
        )
    return budget_key


def _validate_engine_configuration(
    *,
    organization: Any,
    engine_key: str,
    initiated_by: Any,
    module_key: str,
    capability_key: str,
    capability_action: str,
    system_actor_reason: str,
) -> None:
    _validate_engine_tenant(
        organization=organization,
        initiated_by=initiated_by,
        system_actor_reason=system_actor_reason,
    )
    feature_gate = resolve_feature_gate(
        organization=organization,
        actor=initiated_by,
        engine_key=engine_key,
        action="write",
    )
    if not feature_gate.allowed:
        raise EngineRuntimeAccessDenied(
            feature_gate.detail,
            reason_code=feature_gate.reason_code,
        )
    _validate_engine_entry_capability(
        engine_key=engine_key,
        module_key=str(module_key or "").strip(),
        capability_key=str(capability_key or "").strip(),
        capability_action=str(capability_action or "").strip(),
    )


def _authorize_engine_entry_capability(
    *,
    organization: Any,
    initiated_by: Any,
    module_key: str,
    capability_key: str,
    capability_action: str,
    system_actor_reason: str,
    system_actor_grant: str,
) -> None:
    """Authorize the entry door without invoking the capability implementation."""

    from command_center.capabilities import (
        check_capability_permission,
        record_capability_access,
        resolve_capability_contract,
    )
    from command_center.capability_specs import get_capability_action_spec
    from licensing.command_center_service import command_center_entitlement_enabled

    capability = resolve_capability_contract(module_key, capability_key)
    action_spec = get_capability_action_spec(f"{module_key}.{capability_key}.{capability_action}")
    permission_key = capability.permission_key_template.format(
        module_key=module_key,
        capability_key=capability_key,
        action=capability_action,
    )
    denial_stage = ""
    denial_reason = ""
    denial_reason_code = ""
    if capability.entitlement_key and not command_center_entitlement_enabled(
        organization,
        capability.entitlement_key,
    ):
        denial_stage = "entitlement"
        denial_reason = f"organization is not entitled to {capability.entitlement_key}"
        denial_reason_code = "capability_entitlement_denied"
    elif initiated_by is None:
        normalized_grant = str(system_actor_grant or "").strip()
        if not normalized_grant or normalized_grant not in action_spec.system_grants:
            denial_stage = "system_principal"
            denial_reason = (
                f"system grant {normalized_grant!r} is not allowed for " f"{action_spec.key}"
            )
            denial_reason_code = "system_grant_denied"
    elif not check_capability_permission(
        organization=organization,
        actor=initiated_by,
        permission_key=permission_key,
        module_key=module_key,
        capability_key=capability_key,
        action=capability_action,
    ):
        denial_stage = "rbac"
        denial_reason = f"actor is not allowed to {permission_key}"
        denial_reason_code = "capability_rbac_denied"

    allowed = not denial_stage
    record_capability_access(
        organization=organization,
        actor=initiated_by,
        module_key=module_key,
        capability_key=capability_key,
        action=capability_action,
        permission_key=permission_key,
        allowed=allowed,
        access_audit_event_type=capability.access_audit_event_type,
        denial_stage=denial_stage,
        denial_reason=denial_reason,
        denial_reason_code=denial_reason_code,
        system_actor_reason=system_actor_reason if initiated_by is None else "",
        quota_meter_key=capability.quota_meter_key,
    )
    if not allowed:
        raise EngineRuntimeAccessDenied(
            denial_reason,
            reason_code=denial_reason_code,
        )


def _admit_generated_engine_capacity(
    *,
    organization: Any,
    engine_key: str,
    run: Any,
) -> Any:
    decision = evaluate_capacity_request(
        organization=organization,
        engine_key=engine_key,
        budget_key=_engine_capacity_budget_key(engine_key),
        run=run,
        requested={"new_run": True},
        decided_by="engine_runtime_admission",
    )
    if decision.decision != policy_decision_allow_value():
        raise EngineRuntimeAccessDenied(
            "engine capacity admission denied",
            reason_code=decision.reason_code or "capacity_denied",
        )
    return decision


def resolve_engine_runtime_key(engine_key: str, *, runtime_key: str | None = None) -> str:
    """Resolve and validate the runtime contract key for an engine."""

    normalized_engine_key = str(engine_key or "").strip()
    normalized_runtime_key = str(runtime_key or "").strip()
    architecture = get_architecture()
    engine = architecture.engines.get(normalized_engine_key)
    if engine is None:
        raise ValueError(f"Unknown Command Center engine: {normalized_engine_key}")

    declared_runtime_keys = [
        key
        for key, runtime in architecture.engine_runtimes.items()
        if runtime.engine_key == normalized_engine_key
    ]
    if not declared_runtime_keys:
        raise ValueError(
            f"Engine '{normalized_engine_key}' is contract-defined but has no runtime contract."
        )
    if not normalized_runtime_key:
        return declared_runtime_keys[0]
    if normalized_runtime_key not in architecture.engine_runtimes:
        raise ValueError(f"Unknown Command Center engine runtime: {normalized_runtime_key}")
    if normalized_runtime_key not in declared_runtime_keys:
        raise ValueError(
            f"Runtime '{normalized_runtime_key}' is not declared for engine '{normalized_engine_key}'."
        )
    return normalized_runtime_key


def validate_engine_step_contract(
    engine_key: str, *, module_key: str = "", capability_key: str = ""
) -> None:
    """Validate that a step's module/capability belongs to the engine contract."""

    normalized_engine_key = str(engine_key or "").strip()
    normalized_module_key = str(module_key or "").strip()
    normalized_capability_key = str(capability_key or "").strip()
    if not normalized_module_key and not normalized_capability_key:
        return

    architecture = get_architecture()
    engine = architecture.engines.get(normalized_engine_key)
    if engine is None:
        raise ValueError(f"Unknown Command Center engine: {normalized_engine_key}")
    if not normalized_module_key:
        raise ValueError("Engine step capability requires a module_key.")
    module = architecture.modules.get(normalized_module_key)
    if module is None:
        raise ValueError(f"Unknown Command Center module: {normalized_module_key}")
    if normalized_module_key not in engine.module_dependencies:
        raise ValueError(
            f"Module '{normalized_module_key}' is not declared by engine '{normalized_engine_key}'."
        )
    if not normalized_capability_key:
        return
    if normalized_capability_key not in module.capability_keys():
        raise ValueError(
            f"Capability '{normalized_capability_key}' is not declared by module '{normalized_module_key}'."
        )


def runtime_key_for_engine(engine_key: str) -> str:
    """Return the first runtime contract key declared for an engine."""

    architecture = get_architecture()
    for runtime in architecture.engine_runtimes.values():
        if runtime.engine_key == engine_key:
            return runtime.key
    return ""


def record_engine_event(
    *,
    run: Any,
    event_type: str,
    step: Any | None = None,
    severity: str = engine_event_info_severity(),
    message: str = "",
    agent_trace_id: str = "",
    policy_decision_id: str = "",
    data_movement_event_id: str = "",
    approval_decision_id: str = "",
    integration_readback_id: str = "",
    payload: Mapping[str, Any] | None = None,
    value_delta: Mapping[str, Any] | None = None,
) -> Any:
    """Append an audit event for an engine run."""

    return create_engine_event(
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


def start_engine_run(
    *,
    organization: Any,
    engine_key: str,
    runtime_key: str | None = None,
    initiated_by=None,
    safety_mode: str = engine_run_dry_run_safety_mode(),
    context_profile_id: str = "",
    source_contract_key: str = "",
    subject_id: str = "",
    metadata: Mapping[str, Any] | None = None,
    module_key: str = "",
    capability_key: str = "",
    capability_action: str = "",
    system_actor_reason: str = "",
) -> Any:
    """Create a durable engine run and initial audit event."""

    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        # This atomic owns the transaction, so ``app.org_id`` is bound as its
        # FIRST statement and clears when it ends.
        # ``bind_organization_in_current_transaction`` records why
        # ``tenant_database_unit`` is not the right binder inside an atomic the
        # caller already owns.
        bind_organization_in_current_transaction(organization, using=using)
        normalized_engine_key = str(engine_key or "").strip()
        runtime_key = resolve_engine_runtime_key(normalized_engine_key, runtime_key=runtime_key)
        generated_engine = _is_generated_engine(normalized_engine_key)
        if generated_engine:
            _validate_engine_configuration(
                organization=organization,
                engine_key=normalized_engine_key,
                initiated_by=initiated_by,
                module_key=module_key,
                capability_key=capability_key,
                capability_action=capability_action,
                system_actor_reason=system_actor_reason,
            )
        now = timezone.now()
        run = create_engine_run(
            organization=organization,
            engine_key=normalized_engine_key,
            runtime_key=runtime_key,
            safety_mode=safety_mode,
            initiated_by=initiated_by,
            context_profile_id=context_profile_id,
            source_contract_key=source_contract_key,
            subject_id=subject_id,
            metadata=dict(metadata or {}),
            started_at=now,
        )
        capacity_decision = None
        if generated_engine:
            capacity_decision = _admit_generated_engine_capacity(
                organization=organization,
                engine_key=normalized_engine_key,
                run=run,
            )
        record_engine_event(
            run=run,
            event_type="engine_run_started",
            message=f"{normalized_engine_key} started",
            policy_decision_id=(str(capacity_decision.id) if capacity_decision is not None else ""),
            payload={
                "runtime_key": runtime_key,
                "safety_mode": safety_mode,
                "entry_module_key": str(module_key or "").strip(),
                "entry_capability_key": str(capability_key or "").strip(),
                "entry_capability_action": str(capability_action or "").strip(),
                "system_actor_reason": (
                    str(system_actor_reason or "").strip() if initiated_by is None else ""
                ),
            },
        )
        return run


def start_engine_step(
    *,
    run: Any,
    step_key: str,
    module_key: str = "",
    capability_key: str = "",
    input_summary: Mapping[str, Any] | None = None,
) -> Any:
    """Create or mark a run step as running and update the parent run pointer."""

    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        # First statement of this owned atomic: bind ``app.org_id`` for the run's
        # organization before any statement reads (see ``bind_organization_in_current_transaction``).
        bind_organization_in_current_transaction(run.organization_id, using=using)
        validate_engine_step_contract(
            run.engine_key,
            module_key=module_key,
            capability_key=capability_key,
        )
        now = timezone.now()
        # Claim the run BEFORE writing the step: refuses if the run is already terminal
        # (e.g. reaped), so a settled run cannot be flipped back to RUNNING and no
        # orphan step is created on the refused path. Also renews the lease.
        _claim_run_running_or_refuse(run=run, step_key=step_key, now=now)
        step = upsert_engine_step(
            run=run,
            step_key=step_key,
            defaults={
                "organization": run.organization,
                "status": engine_step_running_status(),
                "module_key": module_key,
                "capability_key": capability_key,
                "input_summary": dict(input_summary or {}),
                "started_at": now,
            },
        )
        record_engine_event(
            run=run,
            step=step,
            event_type="engine_step_started",
            message=f"{step_key} started",
            payload={"module_key": module_key, "capability_key": capability_key},
        )
        return step


def _required_admission_key(value: object) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError("admission_key must not be blank")
    if len(normalized) > 255:
        raise ValueError("admission_key must be at most 255 characters")
    return normalized


def _engine_admission_mismatches(
    run: EngineRun,
    *,
    runtime_key: str,
    subject_id: str,
    request_hash: str,
    initiated_by: Any,
) -> list[str]:
    expected_actor_id = getattr(initiated_by, "pk", None)
    return [
        field
        for field, current, expected in (
            ("runtime_key", run.runtime_key, runtime_key),
            ("subject_id", run.subject_id, subject_id),
            ("request_hash", run.request_hash, request_hash),
            ("initiated_by", run.initiated_by_id, expected_actor_id),
        )
        if current != expected
    ]


def ensure_engine_step(
    *,
    run: Any,
    step_key: str,
    request_hash: str,
    module_key: str = "",
    capability_key: str = "",
    input_summary: Mapping[str, Any] | None = None,
) -> Any:
    """Create an immutable stage identity or return its exact idempotent replay."""

    normalized_step_key = str(step_key or "").strip()
    if not normalized_step_key:
        raise ValueError("step_key must not be blank")
    normalized_hash = validate_request_hash(request_hash)
    normalized_module_key = str(module_key or "").strip()
    normalized_capability_key = str(capability_key or "").strip()
    normalized_input = dict(input_summary or {})
    validate_engine_step_contract(
        run.engine_key,
        module_key=normalized_module_key,
        capability_key=normalized_capability_key,
    )
    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        # First statement of this owned atomic: bind ``app.org_id`` for the run's
        # organization before any statement reads (see ``bind_organization_in_current_transaction``). The
        # alias is resolved through the sanctioned accessor, never
        # ``run._state.db or "default"``.
        bind_organization_in_current_transaction(run.organization_id, using=using)
        locked_run = (
            EngineRun.objects.using(using)
            .select_for_update()
            .get(pk=run.pk, organization_id=run.organization_id)
        )
        step = (
            EngineRunStep.objects.using(using)
            .select_for_update()
            .filter(
                organization_id=locked_run.organization_id,
                run=locked_run,
                step_key=normalized_step_key,
            )
            .first()
        )
        if step is not None:
            mismatches = [
                field
                for field, current, expected in (
                    ("request_hash", step.request_hash, normalized_hash),
                    ("module_key", step.module_key, normalized_module_key),
                    ("capability_key", step.capability_key, normalized_capability_key),
                    ("input_summary", step.input_summary, normalized_input),
                )
                if current != expected
            ]
            if mismatches:
                raise EngineRuntimeAdmissionConflict(
                    "engine step identity already binds different work: " + ", ".join(mismatches)
                )
            return step

        # Mirror of _claim_run_running_or_refuse, using the lock this path already
        # holds instead of a compare-and-swap. Checked BEFORE the step row is
        # created so a refused transition writes nothing at all, rather than
        # depending on the atomic to roll an orphan step back. A terminal run
        # accepts no further step transitions: re-leasing a reaped run would
        # resurrect it after its queued work was already settled.
        if locked_run.status in ENGINE_RUN_TERMINAL_STATUSES:
            raise EngineRunAlreadyTerminal(
                f"engine run {locked_run.pk} is {locked_run.status} and cannot start "
                f"step {normalized_step_key!r}"
            )

        now = timezone.now()
        step = EngineRunStep.objects.using(using).create(
            organization_id=locked_run.organization_id,
            run=locked_run,
            step_key=normalized_step_key,
            status=engine_step_running_status(),
            module_key=normalized_module_key,
            capability_key=normalized_capability_key,
            request_hash=normalized_hash,
            input_summary=normalized_input,
            started_at=now,
        )
        locked_run.current_step_key = normalized_step_key
        locked_run.status = engine_run_running_status()
        # Free heartbeat: the run row is already locked and being saved here, so
        # renewing costs no extra lock and preserves the EngineRun-then-Step order.
        locked_run.lease_expires_at = next_lease_expiry(now)
        locked_run.save(
            update_fields=[
                "current_step_key",
                "status",
                "lease_expires_at",
                "updated_at",
            ]
        )
        record_engine_event(
            run=locked_run,
            step=step,
            event_type="engine_step_started",
            message=f"{normalized_step_key} started",
            payload={
                "module_key": normalized_module_key,
                "capability_key": normalized_capability_key,
                "request_hash": normalized_hash,
            },
        )
        return step


def admit_engine_run(
    *,
    organization: Any,
    engine_key: str,
    subject_id: str,
    admission_key: str,
    request_hash: str,
    step_key: str,
    policy_key: str,
    step_request_hash: str = "",
    step_request_hash_factory: Callable[[Any], str] | None = None,
    runtime_key: str | None = None,
    initiated_by: Any = None,
    safety_mode: str = engine_run_dry_run_safety_mode(),
    context_profile_id: str = "",
    source_contract_key: str = "",
    metadata: Mapping[str, Any] | None = None,
    module_key: str = "",
    capability_key: str = "",
    capability_action: str = "",
    system_actor_reason: str = "",
    system_actor_grant: str = "",
    capacity_budget_key: str = "default",
    capacity_requested: Mapping[str, Any] | None = None,
    enqueue_callback: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Atomically admit one idempotent engine run and its first durable work."""

    normalized_engine_key = str(engine_key or "").strip()
    normalized_runtime_key = resolve_engine_runtime_key(
        normalized_engine_key,
        runtime_key=runtime_key,
    )
    normalized_subject_id = str(subject_id or "").strip()
    normalized_admission_key = _required_admission_key(admission_key)
    normalized_request_hash = validate_request_hash(request_hash)
    if bool(step_request_hash) == bool(step_request_hash_factory):
        raise ValueError("provide exactly one of step_request_hash or step_request_hash_factory")
    if step_request_hash_factory is not None and not callable(step_request_hash_factory):
        raise TypeError("step_request_hash_factory must be callable")
    normalized_step_hash = validate_request_hash(step_request_hash) if step_request_hash else ""
    normalized_policy_key = str(policy_key or "").strip()
    if not normalized_policy_key:
        raise ValueError("policy_key must not be blank")
    if enqueue_callback is not None and not callable(enqueue_callback):
        raise TypeError("enqueue_callback must be callable or None")

    _validate_engine_configuration(
        organization=organization,
        engine_key=normalized_engine_key,
        initiated_by=initiated_by,
        module_key=module_key,
        capability_key=capability_key,
        capability_action=capability_action,
        system_actor_reason=system_actor_reason,
    )
    _authorize_engine_entry_capability(
        organization=organization,
        initiated_by=initiated_by,
        module_key=module_key,
        capability_key=capability_key,
        capability_action=capability_action,
        system_actor_reason=system_actor_reason,
        system_actor_grant=system_actor_grant,
    )

    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        # First statement of this owned atomic: bind ``app.org_id`` before the
        # organization lock and the admission read (see ``bind_organization_in_current_transaction``). The
        # alias comes from the sanctioned accessor, never
        # ``organization._state.db or "default"``.
        bind_organization_in_current_transaction(organization, using=using)
        locked_organization = (
            type(organization).objects.using(using).select_for_update().get(pk=organization.pk)
        )
        run = (
            EngineRun.objects.using(using)
            .select_for_update()
            .filter(
                organization=locked_organization,
                engine_key=normalized_engine_key,
                admission_key=normalized_admission_key,
            )
            .first()
        )
        replayed = run is not None
        if run is not None:
            mismatches = _engine_admission_mismatches(
                run,
                runtime_key=normalized_runtime_key,
                subject_id=normalized_subject_id,
                request_hash=normalized_request_hash,
                initiated_by=initiated_by,
            )
            if mismatches:
                raise EngineRuntimeAdmissionConflict(
                    "engine admission identity already binds different work: "
                    + ", ".join(mismatches)
                )
        else:
            run = create_engine_run(
                organization=locked_organization,
                engine_key=normalized_engine_key,
                runtime_key=normalized_runtime_key,
                safety_mode=safety_mode,
                initiated_by=initiated_by,
                context_profile_id=context_profile_id,
                source_contract_key=source_contract_key,
                subject_id=normalized_subject_id,
                admission_key=normalized_admission_key,
                request_hash=normalized_request_hash,
                metadata=dict(metadata or {}),
                started_at=timezone.now(),
            )
            record_engine_event(
                run=run,
                event_type="engine_run_started",
                message=f"{normalized_engine_key} started",
                payload={
                    "runtime_key": normalized_runtime_key,
                    "safety_mode": safety_mode,
                    "admission_key": normalized_admission_key,
                    "request_hash": normalized_request_hash,
                    "system_actor_reason": (
                        str(system_actor_reason or "").strip() if initiated_by is None else ""
                    ),
                },
            )

        if step_request_hash_factory is not None:
            normalized_step_hash = validate_request_hash(step_request_hash_factory(run))
        step = ensure_engine_step(
            run=run,
            step_key=step_key,
            request_hash=normalized_step_hash,
            module_key=module_key,
            capability_key=capability_key,
            input_summary={
                "subject_id": normalized_subject_id,
                "admission_request_hash": normalized_request_hash,
            },
        )

        capacity_policy_key = f"capacity_{capacity_budget_key}"
        if replayed:
            policy_decision = (
                PolicyDecision.objects.using(using)
                .filter(
                    organization=locked_organization,
                    run=run,
                    step=step,
                    policy_key=normalized_policy_key,
                )
                .order_by("-created_at")
                .first()
            )
            capacity_decision = (
                PolicyDecision.objects.using(using)
                .filter(
                    organization=locked_organization,
                    run=run,
                    step=step,
                    policy_key=capacity_policy_key,
                )
                .order_by("-created_at")
                .first()
            )
            if policy_decision is None or capacity_decision is None:
                raise EngineRuntimeAdmissionConflict(
                    "engine admission replay is missing its durable policy decisions"
                )
        else:
            requested_capacity = {
                **dict(capacity_requested or {}),
                "new_run": True,
            }
            capacity_decision = evaluate_capacity_request(
                organization=locked_organization,
                engine_key=normalized_engine_key,
                budget_key=capacity_budget_key,
                run=run,
                step=step,
                requested=requested_capacity,
                decided_by="engine_runtime_admission",
            )
            policy_decision = evaluate_policy(
                organization=locked_organization,
                engine_key=normalized_engine_key,
                policy_key=normalized_policy_key,
                run=run,
                step=step,
                input_summary={
                    "subject_id": normalized_subject_id,
                    "admission_key": normalized_admission_key,
                    "request_hash": normalized_request_hash,
                    "step_request_hash": normalized_step_hash,
                },
                decided_by="engine_runtime_admission",
            )

        admitted = (
            capacity_decision.decision == policy_decision_allow_value()
            and policy_decision.decision == policy_decision_allow_value()
        )
        terminal_replay = replayed and run.status != engine_run_running_status()
        result = {
            "run": run,
            "step": step,
            "policy_decision": policy_decision,
            "capacity_decision": capacity_decision,
            "enqueue_result": None,
            "replayed": replayed,
            "terminal_replay": terminal_replay,
        }
        if admitted and not terminal_replay and enqueue_callback is not None:
            result["enqueue_result"] = enqueue_callback(result)
        elif not admitted and not replayed:
            step.status = engine_step_blocked_status()
            step.blocked_reason = (
                policy_decision.reason_code
                if policy_decision.decision != policy_decision_allow_value()
                else capacity_decision.reason_code
            )
            step.completed_at = timezone.now()
            step.save(
                update_fields=[
                    "status",
                    "blocked_reason",
                    "completed_at",
                    "updated_at",
                ]
            )
            run = finish_engine_run(
                run=run,
                status=engine_run_blocked_status(),
                blocked_reason=step.blocked_reason,
            )
        return result


def engine_stage_authority(
    *,
    run: Any,
    step: Any,
    policy_decision: Any,
    capacity_decision: Any,
    request_hash: str,
    usage_reservation_id: Any | None = None,
) -> EngineStageBoundEffectAuthority:
    """Bind exact engine admission lineage for one segmented outbox effect."""

    normalized_hash = validate_request_hash(request_hash)
    if step.run_id != run.id or step.organization_id != run.organization_id:
        raise EngineRuntimeAdmissionConflict("engine step does not belong to run")
    for label, decision in (
        ("policy", policy_decision),
        ("capacity", capacity_decision),
    ):
        if (
            decision.run_id != run.id
            or decision.step_id != step.id
            or decision.organization_id != run.organization_id
            or decision.engine_key != run.engine_key
        ):
            raise EngineRuntimeAdmissionConflict(f"{label} decision does not belong to engine step")
        if decision.decision != policy_decision_allow_value():
            raise EngineRuntimeAccessDenied(
                f"{label} decision did not allow stage execution",
                reason_code=decision.reason_code or f"{label}_denied",
            )
    if step.request_hash != normalized_hash:
        raise EngineRuntimeAdmissionConflict(
            "engine stage authority request hash does not match the step"
        )
    return EngineStageBoundEffectAuthority(
        engine_run_id=run.id,
        engine_step_id=step.id,
        policy_decision_id=policy_decision.id,
        capacity_decision_id=capacity_decision.id,
        request_hash=normalized_hash,
        usage_reservation_id=usage_reservation_id,
    )


def validate_engine_stage_effect_refs(
    *,
    run: Any,
    step: Any,
    data_movement_refs: tuple[str, ...] | list[str] = (),
    usage_refs: tuple[str, ...] | list[str] = (),
) -> None:
    """Reject stage receipts that cite effects outside their exact lineage."""

    from uuid import UUID

    from licensing.command_center_service import command_center_usage_event_readback

    from .models import DataMovementEvent

    try:
        movement_ids = tuple(UUID(str(value)) for value in data_movement_refs)
        usage_ids = tuple(UUID(str(value)) for value in usage_refs)
    except (TypeError, ValueError, AttributeError) as exc:
        raise EngineRuntimeAdmissionConflict(
            "engine stage effect references must be UUIDs"
        ) from exc
    if len(movement_ids) != len(set(movement_ids)) or len(usage_ids) != len(set(usage_ids)):
        raise EngineRuntimeAdmissionConflict("engine stage effect references must be unique")
    if movement_ids:
        movement_count = DataMovementEvent.objects.filter(
            id__in=movement_ids,
            organization_id=run.organization_id,
            run_id=run.id,
            step_id=step.id,
            engine_key=run.engine_key,
        ).count()
        if movement_count != len(movement_ids):
            raise EngineRuntimeAdmissionConflict(
                "data movement references do not belong to the engine stage"
            )
    if usage_ids:
        usage_rows = command_center_usage_event_readback(
            organization=run.organization,
            engine_key=run.engine_key,
            event_ids=usage_ids,
            engine_run_ids=(run.id,),
            engine_step_ids=(step.id,),
            limit=len(usage_ids),
        )
        if len(usage_rows) != len(usage_ids) or any(
            row["status"] != "committed" for row in usage_rows
        ):
            raise EngineRuntimeAdmissionConflict(
                "usage references do not belong to the engine stage"
            )


def ensure_engine_runtime_context(
    *,
    organization: Any,
    engine_key: str,
    runtime_key: str | None = None,
    initiated_by=None,
    safety_mode: str = engine_run_dry_run_safety_mode(),
    context_profile_id: str = "",
    source_contract_key: str = "",
    subject_id: str = "",
    metadata: Mapping[str, Any] | None = None,
    step_key: str = "",
    module_key: str = "",
    capability_key: str = "",
    input_summary: Mapping[str, Any] | None = None,
    reuse_open_run: bool = True,
    capability_action: str = "",
    system_actor_reason: str = "",
) -> dict[str, Any]:
    """Resolve or create the durable runtime context for module work."""

    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        # First statement of this owned atomic: bind ``app.org_id`` before the
        # reusable-run read below (see ``bind_organization_in_current_transaction``).
        bind_organization_in_current_transaction(organization, using=using)
        run = None
        created_run = False
        created_step = False
        normalized_subject_id = str(subject_id or "").strip()
        normalized_contract_key = str(source_contract_key or "").strip()
        normalized_engine_key = str(engine_key or "").strip()

        if reuse_open_run and (normalized_subject_id or normalized_contract_key):
            run = reusable_engine_run(
                organization=organization,
                engine_key=normalized_engine_key,
                subject_id=normalized_subject_id,
                source_contract_key=normalized_contract_key,
            )

        if run is None:
            run = start_engine_run(
                organization=organization,
                engine_key=normalized_engine_key,
                runtime_key=runtime_key,
                initiated_by=initiated_by,
                safety_mode=safety_mode,
                context_profile_id=context_profile_id,
                source_contract_key=normalized_contract_key,
                subject_id=normalized_subject_id,
                metadata=metadata,
                module_key=module_key,
                capability_key=capability_key,
                capability_action=capability_action,
                system_actor_reason=system_actor_reason,
            )
            created_run = True
        else:
            if _is_generated_engine(normalized_engine_key):
                _validate_engine_configuration(
                    organization=organization,
                    engine_key=normalized_engine_key,
                    initiated_by=initiated_by,
                    module_key=module_key,
                    capability_key=capability_key,
                    capability_action=capability_action,
                    system_actor_reason=system_actor_reason,
                )
                _admit_generated_engine_capacity(
                    organization=organization,
                    engine_key=normalized_engine_key,
                    run=run,
                )
            changed_fields = []
            resolved_runtime_key = resolve_engine_runtime_key(
                normalized_engine_key, runtime_key=runtime_key
            )
            if run.runtime_key != resolved_runtime_key:
                run.runtime_key = resolved_runtime_key
                changed_fields.append("runtime_key")
            if context_profile_id and not run.context_profile_id:
                run.context_profile_id = context_profile_id
                changed_fields.append("context_profile_id")
            if metadata:
                merged_metadata = {**dict(run.metadata or {}), **dict(metadata)}
                if merged_metadata != run.metadata:
                    run.metadata = merged_metadata
                    changed_fields.append("metadata")
            if changed_fields:
                changed_fields.append("updated_at")
                run.save(update_fields=changed_fields)

        step = None
        normalized_step_key = str(step_key or "").strip()
        if normalized_step_key:
            step = engine_step_by_key(
                organization=organization,
                run=run,
                step_key=normalized_step_key,
            )
            if step is None:
                step = start_engine_step(
                    run=run,
                    step_key=normalized_step_key,
                    module_key=module_key,
                    capability_key=capability_key,
                    input_summary=input_summary,
                )
                created_step = True
            elif run.current_step_key != normalized_step_key:
                run.current_step_key = normalized_step_key
                run.save(update_fields=["current_step_key", "updated_at"])

        return {
            "run": run,
            "step": step,
            "created_run": created_run,
            "created_step": created_step,
        }


def find_engine_runtime_lineage(
    *,
    organization: Any,
    engine_key: str,
    run_id: str = "",
    step_id: str = "",
    metadata_filters: Mapping[str, Any] | None = None,
    step_key: str = "",
) -> tuple[Any | None, Any | None]:
    """Resolve an existing Command Center run/step for module work."""

    return engine_runtime_lineage(
        organization=organization,
        engine_key=str(engine_key or "").strip(),
        run_id=str(run_id or "").strip(),
        step_id=str(step_id or "").strip(),
        metadata_filters=metadata_filters,
        step_key=str(step_key or "").strip(),
    )


def complete_engine_step(
    *,
    step: Any,
    output_summary: Mapping[str, Any] | None = None,
    agent_run_id: str = "",
    langfuse_trace_id: str = "",
    policy_decision_id: str = "",
    status: str = engine_step_completed_status(),
    blocked_reason: str = "",
) -> Any:
    """Mark a step complete and emit the step completion event."""

    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        # First statement of this owned atomic: bind ``app.org_id`` for the step's
        # organization before the step write (see ``bind_organization_in_current_transaction``).
        bind_organization_in_current_transaction(step.organization_id, using=using)
        step.status = status
        step.output_summary = dict(output_summary or {})
        step.blocked_reason = blocked_reason
        if agent_run_id:
            step.agent_run_id = agent_run_id
        if langfuse_trace_id:
            step.langfuse_trace_id = langfuse_trace_id
        if policy_decision_id:
            step.policy_decision_id = policy_decision_id
        step.completed_at = timezone.now()
        step.save(
            update_fields=[
                "status",
                "output_summary",
                "blocked_reason",
                "agent_run_id",
                "langfuse_trace_id",
                "policy_decision_id",
                "completed_at",
                "updated_at",
            ]
        )
        record_engine_event(
            run=step.run,
            step=step,
            event_type=f"engine_step_{status}",
            severity=(
                engine_event_blocker_severity()
                if status in {engine_step_blocked_status(), engine_step_failed_status()}
                else engine_event_info_severity()
            ),
            message=blocked_reason or f"{step.step_key} {status}",
            agent_trace_id=langfuse_trace_id or agent_run_id,
            policy_decision_id=policy_decision_id,
            payload=step.output_summary,
        )
        return step


def complete_engine_step_and_enqueue_next(
    *,
    step: Any,
    request_hash: str,
    output_summary: Mapping[str, Any] | None = None,
    step_status: str = engine_step_completed_status(),
    blocked_reason: str = "",
    next_step_key: str | None = None,
    next_step_request_hash: str = "",
    next_module_key: str = "",
    next_capability_key: str = "",
    next_input_summary: Mapping[str, Any] | None = None,
    policy_key: str = "",
    capacity_budget_key: str = "default",
    capacity_requested: Mapping[str, Any] | None = None,
    enqueue_callback: Callable[[dict[str, Any]], Any] | None = None,
    complete_run: bool = False,
    run_status: str = engine_run_completed_status(),
    value_attribution: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Complete a stage and atomically persist/enqueue its exact successor.

    A caller-owned ``transaction.atomic(using=...)`` composes with this helper;
    the inner block is only a savepoint in that case. Domain component-result
    writes made by the caller therefore commit or roll back with the transition.
    """

    normalized_hash = validate_request_hash(request_hash)
    if next_step_key:
        normalized_next_hash = validate_request_hash(next_step_request_hash)
        normalized_policy_key = str(policy_key or "").strip()
        if not normalized_policy_key:
            raise ValueError("policy_key is required for a successor step")
    else:
        normalized_next_hash = ""
        if enqueue_callback is not None:
            raise ValueError("enqueue_callback requires next_step_key")
    if enqueue_callback is not None and not callable(enqueue_callback):
        raise TypeError("enqueue_callback must be callable or None")
    if complete_run and next_step_key:
        raise ValueError("complete_run cannot be combined with next_step_key")
    if next_step_key and step_status != engine_step_completed_status():
        raise ValueError("only a completed step may enqueue a successor")

    using = step._state.db or "default"
    with transaction.atomic(using=using):
        locked_step = (
            EngineRunStep.objects.using(using)
            .select_related("run")
            .select_for_update()
            .get(pk=step.pk, organization_id=step.organization_id)
        )
        run = (
            EngineRun.objects.using(using)
            .select_for_update()
            .get(pk=locked_step.run_id, organization_id=locked_step.organization_id)
        )
        if locked_step.request_hash != normalized_hash:
            raise EngineRuntimeAdmissionConflict(
                "engine step completion request hash does not match admission"
            )
        if next_step_key and run.status != engine_run_running_status():
            raise EngineRuntimeAdmissionConflict(
                "terminal engine run cannot admit a successor step"
            )

        normalized_output = dict(output_summary or {})
        replayed = locked_step.completed_at is not None
        if replayed:
            if (
                locked_step.status != step_status
                or locked_step.output_summary != normalized_output
                or locked_step.blocked_reason != blocked_reason
            ):
                raise EngineRuntimeAdmissionConflict(
                    "engine step was already finalized with a different outcome"
                )
        else:
            locked_step = complete_engine_step(
                step=locked_step,
                output_summary=normalized_output,
                status=step_status,
                blocked_reason=blocked_reason,
            )

        next_step = None
        policy_decision = None
        capacity_decision = None
        if next_step_key:
            next_step = ensure_engine_step(
                run=run,
                step_key=next_step_key,
                request_hash=normalized_next_hash,
                module_key=next_module_key,
                capability_key=next_capability_key,
                input_summary=next_input_summary,
            )
            capacity_policy_key = f"capacity_{capacity_budget_key}"
            capacity_decision = (
                PolicyDecision.objects.using(using)
                .filter(
                    organization_id=run.organization_id,
                    run=run,
                    step=next_step,
                    policy_key=capacity_policy_key,
                )
                .order_by("-created_at")
                .first()
            )
            policy_decision = (
                PolicyDecision.objects.using(using)
                .filter(
                    organization_id=run.organization_id,
                    run=run,
                    step=next_step,
                    policy_key=normalized_policy_key,
                )
                .order_by("-created_at")
                .first()
            )
            if capacity_decision is None:
                capacity_decision = evaluate_capacity_request(
                    organization=run.organization,
                    engine_key=run.engine_key,
                    budget_key=capacity_budget_key,
                    run=run,
                    step=next_step,
                    requested=dict(capacity_requested or {}),
                    decided_by="engine_stage_transition",
                )
            if policy_decision is None:
                policy_decision = evaluate_policy(
                    organization=run.organization,
                    engine_key=run.engine_key,
                    policy_key=normalized_policy_key,
                    run=run,
                    step=next_step,
                    input_summary={
                        "run_request_hash": run.request_hash,
                        "step_request_hash": normalized_next_hash,
                    },
                    decided_by="engine_stage_transition",
                )
            if (
                capacity_decision.decision != policy_decision_allow_value()
                or policy_decision.decision != policy_decision_allow_value()
            ):
                next_step = complete_engine_step(
                    step=next_step,
                    status=engine_step_blocked_status(),
                    blocked_reason=(
                        (
                            policy_decision.reason_code
                            if policy_decision.decision != policy_decision_allow_value()
                            else capacity_decision.reason_code
                        )
                        or "stage_admission_denied"
                    ),
                )
                run = finish_engine_run(
                    run=run,
                    status=engine_run_blocked_status(),
                    blocked_reason=next_step.blocked_reason,
                )
        elif complete_run and run.completed_at is None:
            run = finish_engine_run(
                run=run,
                status=run_status,
                blocked_reason=blocked_reason,
                value_attribution=value_attribution,
            )

        result = {
            "run": run,
            "step": locked_step,
            "next_step": next_step,
            "policy_decision": policy_decision,
            "capacity_decision": capacity_decision,
            "enqueue_result": None,
            "replayed": replayed,
        }
        if (
            next_step is not None
            and next_step.status == engine_step_running_status()
            and enqueue_callback is not None
        ):
            result["enqueue_result"] = enqueue_callback(result)
        return result


def _engine_stage_authority_rows(
    context: EngineStagePreEffectAuthorityContext,
) -> tuple[EngineRun, EngineRunStep, PolicyDecision, PolicyDecision]:
    """Resolve the four rows an engine-stage authority binds, or refuse.

    RETENTION INVARIANT -- read this before writing any pruning job. No
    ``EngineRun``, ``EngineRunStep`` or ``PolicyDecision`` row may be deleted while
    a non-terminal ``TaskOutbox`` row still cites it in ``authority_ref``. That
    reference is a ``JSONField``, so the database enforces nothing: deleting a
    cited row leaves a dangling authority, and every lookup below then raises
    ``InvalidAuthorityBinding``. Because ``settle_engine_run_queued_work`` catches
    only ``AuthorityValidationDenied`` and ``AuthorityEffectAlreadySatisfied``, that
    exception escapes settlement and ``finish_engine_run`` cannot terminalize the
    run -- producing exactly the un-terminalizable orphan that wedges an
    organization's capacity.

    The run-level delete is the sharper edge: ``EngineRunStep.run`` is CASCADE,
    while the outbox row reaches the run only through JSON, so deleting one run
    silently strands its outbox work. Organization deletion is already safe because
    both sides cascade. These tables are append-only and unbounded today, which is
    precisely why a future retention slice is plausible and must scope its deletes
    to runs with no non-terminal cited outbox rows.

    Note the refusals below are deliberately sharp and must stay that way: they are
    data-integrity alarms, not revocation signals. Resilience belongs in the
    callers, which isolate per-run failures, never in a broader catch here.
    """

    run = EngineRun.objects.filter(
        id=context.engine_run_id,
        organization_id=context.org_id,
    ).first()
    if run is None:
        raise InvalidAuthorityBinding("engine stage run does not belong to organization")
    step = EngineRunStep.objects.filter(
        id=context.engine_step_id,
        organization_id=context.org_id,
        run=run,
    ).first()
    if step is None:
        raise InvalidAuthorityBinding("engine stage step does not belong to run")
    policy_decision = PolicyDecision.objects.filter(
        id=context.policy_decision_id,
        organization_id=context.org_id,
        run=run,
        step=step,
    ).first()
    capacity_decision = PolicyDecision.objects.filter(
        id=context.capacity_decision_id,
        organization_id=context.org_id,
        run=run,
        step=step,
        policy_category="capacity",
    ).first()
    if policy_decision is None or capacity_decision is None:
        raise InvalidAuthorityBinding(
            "engine stage authority decisions do not belong to the bound step"
        )
    if policy_decision.engine_key != run.engine_key:
        raise InvalidAuthorityBinding("policy decision engine does not match run")
    if capacity_decision.engine_key != run.engine_key:
        raise InvalidAuthorityBinding("capacity decision engine does not match run")
    return run, step, policy_decision, capacity_decision


def _require_bound_usage_reservation(
    context: EngineStagePreEffectAuthorityContext,
    *,
    run: EngineRun,
    allowed_outcomes: set[str],
) -> None:
    if context.usage_reservation_id is None:
        return
    from licensing.command_center_service import command_center_usage_event_readback

    usage_rows = command_center_usage_event_readback(
        organization=run.organization,
        engine_key=run.engine_key,
        event_ids=(context.usage_reservation_id,),
        limit=1,
    )
    if not usage_rows:
        raise InvalidAuthorityBinding(
            "engine stage usage reservation does not belong to run organization"
        )
    if usage_rows[0]["status"] not in allowed_outcomes:
        raise AuthorityValidationDenied(reason_code="usage_reservation_not_active")


def require_engine_step_authority(
    context: EngineStagePreEffectAuthorityContext,
) -> None:
    """Reauthorize an exact stage immediately before segmented external work.

    The whole check runs under one bind for ``context.org_id``. The outbox calls
    this validator from callers that already bind the same organization and from
    callers that own no transaction. The leg passes through the first kind and
    owns a bound transaction for the second. Binding only the row lookup is not
    enough: the policy, capacity and usage reads below are tenant reads too.

    THE TENANT-DATABASE TOKEN IS PUBLISHED HERE TOO (campaign
    routed-access-binds slice-4). The GUC leg below binds ``app.org_id`` and
    publishes nothing else, so a process holding no tenant-database binding (a
    plain task, a management command, an in-process caller) still tripped the
    routed-access observer -- the largest measured command_center population
    named this validator's authority-row reads. The token leg is inert at
    flag-off and a nested no-op inside the delivery bind, so only the token-less
    legs change. Its roster resolve runs inside the caller's open transaction at
    flag-on, the same accepted trade the ``ai_video`` worker shape makes.
    """

    if not isinstance(context, EngineStagePreEffectAuthorityContext):
        raise TypeError("engine stage authority requires EngineStagePreEffectAuthorityContext")
    with bound_organization_leg(context.org_id):
        _require_engine_step_authority(context)


def _require_engine_step_authority(
    context: EngineStagePreEffectAuthorityContext,
) -> None:
    from task_outbox.authority import AuthorityEffectAlreadySatisfied

    run, step, policy_decision, capacity_decision = _engine_stage_authority_rows(context)
    if step.request_hash != context.request_hash:
        raise InvalidAuthorityBinding("engine stage request hash does not match step")
    if step.status in {
        engine_step_completed_status(),
        engine_step_blocked_status(),
        engine_step_failed_status(),
        "skipped",
    }:
        if step.completed_at is None:
            raise InvalidAuthorityBinding(
                "terminal engine stage is missing its durable completion checkpoint"
            )
        _require_bound_usage_reservation(
            context,
            run=run,
            allowed_outcomes={"committed"},
        )
        raise AuthorityEffectAlreadySatisfied(
            "engine stage already has an exact durable terminal checkpoint"
        )
    if run.status != engine_run_running_status():
        raise AuthorityValidationDenied(reason_code="engine_run_not_running")
    if step.status != engine_step_running_status():
        raise AuthorityValidationDenied(reason_code="engine_step_not_running")
    if policy_decision.decision != policy_decision_allow_value():
        raise AuthorityValidationDenied(reason_code=policy_decision.reason_code or "policy_denied")
    if capacity_decision.decision != policy_decision_allow_value():
        raise AuthorityValidationDenied(
            reason_code=capacity_decision.reason_code or "capacity_denied"
        )
    active_policy = active_policy_configuration_row(
        organization=run.organization,
        engine_key=run.engine_key,
        policy_key=policy_decision.policy_key,
    )
    policy_output = dict(policy_decision.output_summary or {})
    if (
        active_policy is None
        or str(active_policy.id) != str(policy_output.get("configuration_id") or "")
        or active_policy.version != policy_output.get("version")
    ):
        raise AuthorityValidationDenied(reason_code="policy_authority_stale")
    capacity_output = dict(capacity_decision.output_summary or {})
    active_capacity = active_capacity_budget_row(
        organization=run.organization,
        engine_key=run.engine_key,
        budget_key=str(capacity_output.get("budget_key") or "").strip()
        or capacity_decision.policy_key.removeprefix("capacity_"),
    )
    if (
        active_capacity is None
        or str(active_capacity.id) != str(capacity_output.get("budget_id") or "")
        or active_capacity.version != capacity_output.get("version")
    ):
        raise AuthorityValidationDenied(reason_code="capacity_authority_stale")
    _require_bound_usage_reservation(
        context,
        run=run,
        allowed_outcomes={"reserved", "committed"},
    )


def finalize_engine_step_authority(
    context: EngineStagePreEffectAuthorityContext,
    outcome: AuthorityEffectOutcome,
) -> None:
    """Require durable terminal stage/usage receipts before outbox completion.

    The reads run under one bind for ``context.org_id``, for the same reason as
    :func:`require_engine_step_authority` -- including the tenant-database token
    leg that function's docstring records.
    """

    if outcome is not AuthorityEffectOutcome.SUCCEEDED:
        raise ValueError("engine stage finalization only accepts success")
    with bound_organization_leg(context.org_id):
        _finalize_engine_step_authority(context)


def _finalize_engine_step_authority(
    context: EngineStagePreEffectAuthorityContext,
) -> None:
    run, step, _policy_decision, _capacity_decision = _engine_stage_authority_rows(context)
    if step.request_hash != context.request_hash:
        raise InvalidAuthorityBinding("engine stage request hash does not match step")
    if step.status not in {
        engine_step_completed_status(),
        engine_step_blocked_status(),
        engine_step_failed_status(),
        "skipped",
    }:
        raise AuthorityValidationDenied(reason_code="engine_step_not_terminal")
    _require_bound_usage_reservation(
        context,
        run=run,
        allowed_outcomes={"committed"},
    )


def record_engine_stage_poison_alert(context: PoisonedAuthorityWork) -> None:
    """Correlate exhausted outbox retries to the platform run and alert stream.

    The whole handler runs under one bind for ``context.org_id``. The outbox
    binds its own alias, but the reads and writes below route through
    ``current_tenant_db_alias()``. The leg passes through a live bind for the
    same organization and owns a bound transaction when the caller has none.
    The run and step reads are followed by event and alert writes, so binding
    only the reads is not enough.
    """

    with bound_organization_leg(context.org_id):
        _record_engine_stage_poison_alert(context)


def _record_engine_stage_poison_alert(context: PoisonedAuthorityWork) -> None:
    authority = EngineStageBoundEffectAuthority.from_payload(context.authority_ref)
    run = EngineRun.objects.filter(
        id=authority.engine_run_id,
        organization_id=context.org_id,
    ).first()
    step = EngineRunStep.objects.filter(
        id=authority.engine_step_id,
        organization_id=context.org_id,
        run=run,
    ).first()
    if run is None or step is None:
        raise InvalidAuthorityBinding("poisoned engine stage no longer belongs to its admitted run")
    if step.status == engine_step_running_status():
        step = complete_engine_step(
            step=step,
            status=engine_step_failed_status(),
            blocked_reason=context.safe_error_code,
        )
    if run.status == engine_run_running_status():
        run = finish_engine_run(
            run=run,
            status=engine_run_failed_status(),
            blocked_reason=context.safe_error_code,
        )
    alert = create_alert_event(
        organization=run.organization,
        run=run,
        engine_key=run.engine_key,
        category="engine_stage_poisoned",
        severity=alert_critical_severity(),
        title="Engine stage exhausted retries",
        message=context.safe_error_code,
        payload={
            "outbox_ref": str(context.outbox_ref),
            "task_name": context.task_name,
            "run_id": str(run.id),
            "step_id": str(step.id),
            "step_key": step.step_key,
            "attempt_count": context.attempt_count,
            "safe_error_code": context.safe_error_code,
        },
    )
    record_engine_event(
        run=run,
        step=step,
        event_type="engine_stage_poisoned",
        severity=engine_event_blocker_severity(),
        message=context.safe_error_code,
        payload={
            "alert_event_id": str(alert.id),
            "outbox_ref": str(context.outbox_ref),
            "attempt_count": context.attempt_count,
        },
    )


def record_engine_stage_authority_denial(context: DeniedAuthorityWork) -> None:
    """Terminalize bound lineage when current authority revokes queued work.

    The whole handler runs under one bind for ``context.org_id``, for the same
    reason as :func:`record_engine_stage_poison_alert`.
    """

    with bound_organization_leg(context.org_id):
        _record_engine_stage_authority_denial(context)


def _record_engine_stage_authority_denial(context: DeniedAuthorityWork) -> None:
    authority = EngineStageBoundEffectAuthority.from_payload(context.authority_ref)
    run = EngineRun.objects.filter(
        id=authority.engine_run_id,
        organization_id=context.org_id,
    ).first()
    step = EngineRunStep.objects.filter(
        id=authority.engine_step_id,
        organization_id=context.org_id,
        run=run,
    ).first()
    if run is None or step is None:
        raise InvalidAuthorityBinding("denied engine stage no longer belongs to its admitted run")
    if step.status == engine_step_running_status():
        step = complete_engine_step(
            step=step,
            status=engine_step_blocked_status(),
            blocked_reason=context.reason_code,
        )
    if run.status == engine_run_running_status():
        run = finish_engine_run(
            run=run,
            status=engine_run_blocked_status(),
            blocked_reason=context.reason_code,
        )
    record_engine_event(
        run=run,
        step=step,
        event_type="engine_stage_authority_denied",
        severity=engine_event_blocker_severity(),
        message=context.reason_code,
        payload={
            "outbox_ref": str(context.outbox_ref),
            "task_name": context.task_name,
            "request_hash": context.request_hash,
        },
    )


def register_engine_stage_authority_handlers() -> None:
    """Register the platform owner for typed engine-stage outbox authority."""

    register_pre_effect_authority_validator(
        EngineStageBoundEffectAuthority.kind,
        require_engine_step_authority,
    )
    register_post_effect_authority_finalizer(
        EngineStageBoundEffectAuthority.kind,
        finalize_engine_step_authority,
    )
    register_poisoned_authority_handler(
        EngineStageBoundEffectAuthority.kind,
        record_engine_stage_poison_alert,
    )
    register_denied_authority_handler(
        EngineStageBoundEffectAuthority.kind,
        record_engine_stage_authority_denial,
    )


def _alert_delivery_channels(preferences: Mapping[str, Any]) -> list[str]:
    channels = preferences.get("channels") or []
    if isinstance(channels, str):
        channels = [channels]
    allowed_channels = allowed_alert_delivery_channels()
    normalized = []
    for channel in channels:
        value = str(channel or "").strip()
        if value in allowed_channels and value not in normalized:
            normalized.append(value)
    return normalized


def materialize_alert_deliveries(*, alert: Any) -> dict[str, Any]:
    """Create durable delivery/readiness rows for an alert without sending transports."""

    preferences = dict(alert.delivery_preferences or {})
    channels = _alert_delivery_channels(preferences)
    contract_key = str(preferences.get("contract_key") or "").strip()
    allowed_to_send = bool(preferences.get("allowed_to_send"))
    blocked_reason = str(preferences.get("reason") or "").strip()
    if not allowed_to_send and not blocked_reason:
        blocked_reason = "delivery_connector_not_authorized"

    from .alert_transport import resolve_alert_delivery_authorization

    for channel in channels:
        route = active_alert_route_for_channel(
            alert=alert,
            contract_key=contract_key,
            channel=channel,
        )
        (
            status,
            channel_allowed_to_send,
            channel_blocked_reason,
        ) = resolve_alert_delivery_authorization(
            channel=channel,
            route=route,
            preferences_allowed_to_send=allowed_to_send,
        )
        reason = channel_blocked_reason or (
            "" if status == queued_alert_delivery_status() else blocked_reason
        )
        idempotency_key = f"{alert.id}:{contract_key or 'default'}:{channel}"
        upsert_alert_delivery(
            idempotency_key=idempotency_key,
            defaults={
                "organization": alert.organization,
                "alert_event": alert,
                "route": route,
                "contract_key": contract_key,
                "channel": channel,
                "status": status,
                "allowed_to_send": channel_allowed_to_send,
                "blocked_reason": reason,
                "payload": {
                    "alert_event_id": str(alert.id),
                    "alert_url": f"/command-center/alert-events/{alert.id}",
                    "title": alert.title,
                    "severity": alert.severity,
                    "category": alert.category,
                    "engine_key": alert.engine_key,
                    "provider_key": alert.provider_key,
                    "route_id": str(route.id) if route else "",
                },
            },
        )

    counts = alert_delivery_counts(
        organization=alert.organization,
        alert=alert,
        channels=channels,
    )
    return {
        **counts,
        "channels": channels,
    }


def record_alert_event(
    *,
    organization: Any,
    category: str,
    severity: str,
    title: str,
    message: str = "",
    run: Any | None = None,
    engine_key: str = "",
    module_key: str = "",
    provider_key: str = "",
    audience: list[Any] | None = None,
    delivery_preferences: Mapping[str, Any] | None = None,
    payload: Mapping[str, Any] | None = None,
) -> Any:
    """Create a high-signal Command Center alert and link it into the run stream."""

    alert = create_alert_event(
        organization=organization,
        run=run,
        engine_key=engine_key or (run.engine_key if run else ""),
        module_key=module_key,
        provider_key=provider_key,
        category=category,
        severity=severity,
        title=title,
        message=message,
        audience=list(audience or []),
        delivery_preferences=dict(delivery_preferences or {}),
        payload=dict(payload or {}),
    )
    materialize_alert_deliveries(alert=alert)
    dispatch_alert_deliveries(alert=alert)
    if run is not None:
        record_engine_event(
            run=run,
            event_type="alert_raised",
            severity=(
                engine_event_blocker_severity()
                if severity in alert_high_severities()
                else engine_event_warning_severity()
            ),
            message=title,
            payload={
                "alert_event_id": str(alert.id),
                "category": category,
                "severity": severity,
                "module_key": module_key,
                "provider_key": provider_key,
                **dict(payload or {}),
            },
        )
    return alert


@contextmanager
def lock_open_engine_run(*, run: Any) -> Iterator[Any | None]:
    """Lock one run row and yield it only while it is still open.

    FAULT-2 (row F2). Two admission sweeps can both read a child's run as open and
    both cancel it. ``finish_engine_run`` is already one-shot, but a caller that
    settles OTHER state after it (the step, the campaign's terminal status, the stop
    trace) needs to know whether IT made the terminal transition. This opens an
    atomic on the tenant alias, takes ``SELECT ... FOR UPDATE`` on the run, and
    yields the locked row, or ``None`` when the run is already terminal. Work done
    inside the block is serialized with every other terminal writer of the run.
    """

    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        bind_organization_in_current_transaction(run.organization_id, using=using)
        locked_run = (
            EngineRun.objects.using(using)
            .select_for_update()
            .get(pk=run.pk, organization_id=run.organization_id)
        )
        yield None if locked_run.status in ENGINE_RUN_TERMINAL_STATUSES else locked_run


#: Run ``metadata`` key of a module's infrastructure wait record (a parked run).
INFRASTRUCTURE_WAIT_METADATA_KEY = "infrastructure_wait"
#: What an infrastructure wait update does to the run's concurrent-run lease.
INFRASTRUCTURE_CAPACITY_RELEASE = "release"
INFRASTRUCTURE_CAPACITY_RECLAIM = "reclaim"


def update_engine_run_infrastructure_wait(
    *,
    organization_id: Any,
    engine_key: str,
    run_id: Any,
    decide: Callable[[Mapping[str, Any] | None, Any], tuple[Mapping[str, Any], str] | None],
    only_if_state: str = "",
) -> Mapping[str, Any] | None:
    """Store a module's infrastructure wait record on one open run, under the run lock.

    ``decide(current_record, now)`` returns ``(new_record, capacity)`` or ``None`` (no change).
    ``capacity`` is ``release`` (a parked run: its lease lapses NOW, so it leaves the
    concurrent-run count of ``running_engine_run_count`` and does not starve other runs),
    ``reclaim`` (it works again: the lease is renewed, so it counts again), or ``""``.
    Lapsing the lease is the reversible capacity exit that ``engine_run_lease`` already
    defines; the reaper still cannot terminalize the run (12 h floor and the open outbox row).

    ``only_if_state`` skips the lock when the stored record is not in that state, so the
    common "nothing is parked" check costs one indexed read and no row lock.
    Returns the stored record, or ``None`` when the run is missing, terminal, or unchanged.
    """

    using = current_tenant_db_alias()
    base = EngineRun.objects.using(using).filter(
        pk=run_id, organization_id=organization_id, engine_key=str(engine_key or "")
    )
    if only_if_state and not base.filter(
        **{f"metadata__{INFRASTRUCTURE_WAIT_METADATA_KEY}__state": only_if_state}
    ).exists():
        return None
    with transaction.atomic(using=using):
        bind_organization_in_current_transaction(organization_id, using=using)
        locked_run = base.select_for_update().first()
        if locked_run is None or locked_run.status in ENGINE_RUN_TERMINAL_STATUSES:
            return None
        metadata = dict(locked_run.metadata) if isinstance(locked_run.metadata, Mapping) else {}
        current = metadata.get(INFRASTRUCTURE_WAIT_METADATA_KEY)
        now = timezone.now()
        outcome = decide(current if isinstance(current, Mapping) else None, now)
        if outcome is None:
            return None
        record, capacity = outcome
        metadata[INFRASTRUCTURE_WAIT_METADATA_KEY] = dict(record)
        locked_run.metadata = metadata
        fields = ["metadata", "updated_at"]
        if capacity == INFRASTRUCTURE_CAPACITY_RELEASE:
            locked_run.lease_expires_at = now
            fields.append("lease_expires_at")
        elif capacity == INFRASTRUCTURE_CAPACITY_RECLAIM:
            locked_run.lease_expires_at = next_lease_expiry(now)
            fields.append("lease_expires_at")
        locked_run.save(update_fields=fields)
        return metadata[INFRASTRUCTURE_WAIT_METADATA_KEY]


def engine_run_infrastructure_waits(
    *, organization_id: Any, engine_key: str, run_ids: list[Any]
) -> dict[str, Mapping[str, Any]]:
    """The stored infrastructure wait record of each run that has one, by run id."""

    if not run_ids:
        return {}
    using = current_tenant_db_alias()
    rows = (
        EngineRun.objects.using(using)
        .filter(
            organization_id=organization_id,
            engine_key=str(engine_key or ""),
            pk__in=list(run_ids),
        )
        .filter(metadata__has_key=INFRASTRUCTURE_WAIT_METADATA_KEY)
        .values_list("pk", f"metadata__{INFRASTRUCTURE_WAIT_METADATA_KEY}")
    )
    return {str(pk): record for pk, record in rows if isinstance(record, Mapping)}


def finish_engine_run(
    *,
    run: Any,
    status: str = engine_run_completed_status(),
    blocked_reason: str = "",
    value_attribution: Mapping[str, Any] | None = None,
    terminal_reason: str = "",
    emit_alert: bool = True,
) -> Any:
    """Finish a run and atomically settle its queued engine-stage work.

    Terminal transitions are one-shot. Once a run is terminal this is a no-op,
    because there are now two writers: the owning worker and the stale-run
    reaper. Without the guard the loser of that race would overwrite the winner's
    status, run ``settle_engine_run_queued_work`` a second time, and append a
    duplicate terminal event and alert to the ledger -- so a reaped run could be
    silently resurrected to COMPLETED.
    """

    terminal_statuses = ENGINE_RUN_TERMINAL_STATUSES
    if status not in terminal_statuses:
        raise ValueError(f"finish_engine_run requires a terminal status, got {status!r}")

    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        # First statement of this owned atomic: bind ``app.org_id`` for the run's
        # organization before the terminal re-read (see ``bind_organization_in_current_transaction``). The
        # alias is resolved through the sanctioned accessor, never
        # ``run._state.db or "default"``.
        bind_organization_in_current_transaction(run.organization_id, using=using)
        locked_run = (
            EngineRun.objects.using(using)
            .select_for_update()
            .get(pk=run.pk, organization_id=run.organization_id)
        )
        if locked_run.status in terminal_statuses:
            for field_name in (
                "status",
                "blocked_reason",
                "value_attribution",
                "completed_at",
                "terminal_reason",
                "lease_expires_at",
                "updated_at",
            ):
                setattr(run, field_name, getattr(locked_run, field_name))
            return run
        locked_run.status = status
        locked_run.blocked_reason = blocked_reason
        if value_attribution is not None:
            locked_run.value_attribution = dict(value_attribution)
        if terminal_reason:
            locked_run.terminal_reason = terminal_reason
        locked_run.completed_at = timezone.now()
        # A terminal run holds no lease: it must never be counted as running, and
        # must never look reapable again.
        locked_run.lease_expires_at = None
        locked_run.save(
            using=using,
            update_fields=[
                "status",
                "blocked_reason",
                "value_attribution",
                "terminal_reason",
                "completed_at",
                "lease_expires_at",
                "updated_at",
            ],
        )
        settle_engine_run_queued_work(
            organization_id=locked_run.organization_id,
            engine_run_id=locked_run.id,
            using=using,
        )
        if locked_run.value_attribution:
            record_engine_event(
                run=locked_run,
                event_type="value_metric_recorded",
                severity=engine_event_info_severity(),
                message=f"{locked_run.engine_key} value attribution recorded",
                payload={"status": status, "blocked_reason": blocked_reason},
                value_delta=locked_run.value_attribution,
            )
        terminal_event = record_engine_event(
            run=locked_run,
            event_type=f"engine_run_{status}",
            severity=(
                engine_event_blocker_severity()
                if status in {engine_run_blocked_status(), engine_run_failed_status()}
                else engine_event_info_severity()
            ),
            message=blocked_reason or f"{locked_run.engine_key} {status}",
            value_delta=locked_run.value_attribution,
        )
        if emit_alert and status in {engine_run_blocked_status(), engine_run_failed_status()}:
            record_alert_event(
                organization=locked_run.organization,
                run=locked_run,
                engine_key=locked_run.engine_key,
                category=f"engine_run_{status}",
                severity=(
                    alert_error_severity()
                    if status == engine_run_failed_status()
                    else alert_warning_severity()
                ),
                title=f"{locked_run.engine_key} {status}",
                message=blocked_reason or terminal_event.message,
                payload={
                    "engine_run_id": str(locked_run.id),
                    "terminal_event_id": str(terminal_event.id),
                    "status": status,
                    "blocked_reason": blocked_reason,
                    "current_step_key": locked_run.current_step_key,
                },
            )
        for field_name in (
            "status",
            "blocked_reason",
            "value_attribution",
            "terminal_reason",
            "completed_at",
            "lease_expires_at",
            "updated_at",
        ):
            setattr(run, field_name, getattr(locked_run, field_name))
        return run
