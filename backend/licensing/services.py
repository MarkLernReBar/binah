"""Runtime entitlement checks and quota helpers."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from licensing.catalog import ensure_default_subscription, get_default_plan_version
from licensing.compiler import compile_entitlement_snapshot, snapshot_payload
from licensing.constants import METER_AI_TOKENS, METER_TO_CAPABILITY
from licensing.models import (
    EntitlementSnapshot,
    OrganizationSubscription,
    PlanVersion,
    PlanVersionFeature,
    UsageEvent,
)
from licensing.org_binding import _bind_task_organization_guc
from users.models import Organization
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import get_current_organization_id


class UsageIdempotencyConflict(ValueError):
    """A retry key was reused for materially different usage."""


class UsageQuotaExceeded(PermissionError):
    """A meter is spent, so the work must not start.

    This is a governable, permanent condition until an organization admin acts
    on it, and it is NOT a permission disagreement, a provider fault, or a
    transient: repeating the identical request cannot succeed. It subclasses
    ``PermissionError`` so every existing ``except PermissionError`` boundary
    keeps working, and it carries ``reason_code`` so the boundary that reports
    it can name the meter instead of flattening it into the generic
    ``agent_error`` sentence with a retry affordance that cannot work.

    ``meter_key`` rides the exception for logs only. Neither the meter nor the
    numbers reach a client: the envelope's detail is a token, never exception
    text (see ``ai_agents.error_sanitization.operator_detail_for``).
    """

    def __init__(
        self,
        message: str,
        *,
        meter_key: str = "",
        reason_code: str = "",
    ) -> None:
        super().__init__(message)
        self.meter_key = str(meter_key or "")
        self.reason_code = str(reason_code or "")


@dataclass(frozen=True)
class UsageReservation:
    event: UsageEvent
    should_execute: bool
    reservation_token: str = ""


@dataclass(frozen=True)
class UsageContext:
    """Canonical attribution carried by every non-legacy usage event."""

    organization: Any
    actor_id: str = ""
    system_actor_reason: str = ""
    module_key: str = ""
    engine_key: str = ""
    capability_key: str = ""
    operation: str = ""
    idempotency_key: str = ""

    def __post_init__(self) -> None:
        normalized = {
            field: str(getattr(self, field) or "").strip()
            for field in (
                "actor_id",
                "system_actor_reason",
                "module_key",
                "engine_key",
                "capability_key",
                "operation",
                "idempotency_key",
            )
        }
        for field, value in normalized.items():
            object.__setattr__(self, field, value)
        if self.organization is None or getattr(self.organization, "pk", None) is None:
            raise ValueError("organization must be a persisted tenant")
        if bool(self.actor_id) == bool(self.system_actor_reason):
            raise ValueError("usage context requires exactly one actor_id or system_actor_reason")
        if not self.module_key:
            raise ValueError("usage context requires module_key")
        if not self.operation:
            raise ValueError("usage context requires operation")
        if not self.idempotency_key:
            raise ValueError("usage context requires idempotency_key")


# Snapshots already read inside the innermost ``snapshot_read_once`` block, by
# organization id. ``None`` outside any block, so ``get_snapshot`` reads every
# time, as it always has.
_SNAPSHOT_READ_ONCE: ContextVar[dict[str, EntitlementSnapshot] | None] = ContextVar(
    "licensing_snapshot_read_once", default=None
)


@contextmanager
def snapshot_read_once() -> Iterator[None]:
    """Inside this block, ``get_snapshot`` reads each organization's snapshot once.

    For ONE operation that asks about many feature keys (capability discovery
    asks about every action in the catalog). The remembered snapshots belong to
    this block only: they are dropped when it exits, a nested block starts
    empty, and they are keyed by organization so a second tenant read inside
    the block is read on its own. Nothing outlives the block -- no process
    cache, nothing shared with another request or another thread.
    """

    token = _SNAPSHOT_READ_ONCE.set({})
    try:
        yield
    finally:
        _SNAPSHOT_READ_ONCE.reset(token)


def get_snapshot(organization) -> EntitlementSnapshot:
    """Read the tenant's compiled snapshot, provisioning the default if absent.

    THE READ AND THE PROVISIONING WRITE MUST RUN UNDER A TENANT BIND. The
    entitlement tables carry an organization, so once ``cc_app`` removes
    ``BYPASSRLS`` a fail-closed policy applies: an UNSET ``app.org_id`` blanks
    this read SILENTLY, ``.first()`` returns ``None``, and the miss branch below
    runs ``ensure_default_subscription`` against an unbound connection. That
    write reassigns ``subscription.plan_version`` (``licensing/catalog.py``) and
    can DOWNGRADE a paying tenant with no error.

    ``tenant_database_unit_if_unbound`` IS NO LONGER THE FAIL-OPEN SHAPE IT
    ONCE WAS. It used to key its passthrough leg on the ambient organization
    ContextVar, and worker paths in this tree set that ContextVar WITHOUT
    writing a GUC (``tenancy/celery_context.py``'s ``task_prerun`` receiver and
    ``tenancy/celery_guards.py``'s budgeting set), so on those paths it bound
    nothing and yielded as though it had. It now reads the same connection bind
    record this module reads, so this read still uses the local binder for the
    binder's own reasons: a blank identity yields to preserve the
    organization-less modes, and it never clears the caller's ambient context.

    ``_bind_task_organization_guc`` IS THE RIGHT PRIMITIVE. Its no-op leg keys on
    CONNECTION-LEVEL BIND-RECORD LIVENESS plus an identity match, not on a bare
    context variable: a caller-owned live bind (request middleware, several
    workers) is a clean no-op, while an ambient-only context is upgraded to a
    real bind. The alias comes from ``current_tenant_db_alias`` inside the
    binder -- the sole sanctioned ``using=`` source, so the GUC and the routed
    statement land on ONE alias. The scope wraps DATABASE WORK ONLY -- this
    function makes no provider, model, or network call -- and is exited before
    returning.
    """

    already_read = _SNAPSHOT_READ_ONCE.get()
    read_key = str(organization.id)
    if already_read is not None and read_key in already_read:
        return already_read[read_key]
    with _bind_task_organization_guc(organization.id):
        snapshot = EntitlementSnapshot.objects.filter(organization=organization).first()
        if snapshot is None:
            ensure_default_subscription(organization)
            snapshot = EntitlementSnapshot.objects.get(organization=organization)
    if already_read is not None:
        already_read[read_key] = snapshot
    return snapshot


def licensing_payload_for_organization(organization) -> dict[str, Any]:
    snapshot = get_snapshot(organization)
    return snapshot_payload(snapshot)


def subscription_plan_summary(organization) -> dict[str, Any]:
    subscription = (
        OrganizationSubscription.objects.select_related("plan_version__plan")
        .filter(organization=organization)
        .first()
    )
    if subscription is None:
        return {"slug": "", "version": None}
    return {
        "slug": subscription.plan_version.plan.slug,
        "version": subscription.plan_version.version,
    }


def check(organization, feature_key: str) -> bool:
    snapshot = get_snapshot(organization)
    return bool((snapshot.features or {}).get(feature_key))


def check_existing(organization: Organization, feature_key: str) -> bool:
    """Read a compiled grant without provisioning an uninitialized tenant."""
    if not isinstance(organization, Organization) or organization.pk is None or organization._state.adding:
        raise ValueError("a persisted organization is required")
    with _bind_task_organization_guc(organization.id) as alias:
        snapshot = (
            EntitlementSnapshot.objects.using(alias)
            .filter(organization_id=organization.id)
            .first()
        )
        return bool(snapshot and (snapshot.features or {}).get(feature_key))


def _plan_limit(organization, feature_key: str) -> int | None:
    snapshot = get_snapshot(organization)
    raw = (snapshot.limits or {}).get(feature_key)
    if raw is None:
        return None
    return int(raw)


def _quota_policy_limit(organization, meter_key: str) -> int | None:
    from licensing.models import QuotaPolicy

    with _bind_task_organization_guc(getattr(organization, "id", organization)):
        policy = QuotaPolicy.objects.filter(
            organization=organization,
            meter_key=meter_key,
        ).first()
    if policy is None or policy.hard_limit is None:
        return None
    return int(policy.hard_limit)


METER_LIMIT_SOURCE_PLAN = "plan"
METER_LIMIT_SOURCE_ORG_OVERRIDE = "org_override"
METER_LIMIT_SOURCE_UNLIMITED = "unlimited"
METER_LIMIT_SOURCE_NOT_ON_PLAN = "not_on_plan"


def _resolve_meter_limit(organization, meter_key: str) -> tuple[int | None, str]:
    """Return ``(limit, source)`` for a meter: the ONE limit precedence.

    Enforcement (``quota_remaining``) and display (``meter_usage_state``) both
    read the cap through here, so they cannot disagree about which number
    applies. Precedence: a ``QuotaPolicy`` with a non-null ``hard_limit`` wins
    (``org_override``); otherwise the compiled plan limit (``plan``); otherwise
    no cap (``unlimited``, limit ``None``). ``QuotaPolicy.overage_allowed`` and
    ``overage_unit_price_cents`` are ignored here, as enforcement ignores them.
    """

    capability = METER_TO_CAPABILITY.get(meter_key)
    if not capability:
        return None, METER_LIMIT_SOURCE_UNLIMITED
    policy_limit = _quota_policy_limit(organization, meter_key)
    if policy_limit is not None:
        return policy_limit, METER_LIMIT_SOURCE_ORG_OVERRIDE
    plan_limit = _plan_limit(organization, capability)
    if plan_limit is not None:
        return plan_limit, METER_LIMIT_SOURCE_PLAN
    return None, METER_LIMIT_SOURCE_UNLIMITED


def limit(organization, feature_key: str) -> int | None:
    return _plan_limit(organization, feature_key)


def _month_start() -> timezone.datetime:
    now = timezone.now()
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _next_month_start(month_start):
    """The first instant of the calendar month after ``month_start``."""

    if month_start.month == 12:
        return month_start.replace(year=month_start.year + 1, month=1)
    return month_start.replace(month=month_start.month + 1)


def _counted_usage(organization, meter_key: str, *, start, end=None) -> int:
    """Sum the counted usage for ``meter_key`` in ``[start, end)``.

    The one counting rule: the calendar-month read and the windowed display
    read both come through here, so they cannot disagree about which outcomes
    count. ``end=None`` leaves the range open-ended (the month so far).
    """

    filters = {
        "organization": organization,
        "meter_key": meter_key,
        "created_at__gte": start,
        "outcome__in": (
            UsageEvent.Outcome.LEGACY,
            UsageEvent.Outcome.RESERVED,
            UsageEvent.Outcome.COMMITTED,
        ),
    }
    if end is not None:
        filters["created_at__lt"] = end
    with _bind_task_organization_guc(getattr(organization, "id", organization)):
        total = (
            UsageEvent.objects.filter(**filters).aggregate(total=Sum("quantity"))["total"]
            or 0
        )
    return int(total)


def usage_total(organization, meter_key: str) -> int:
    return _counted_usage(organization, meter_key, start=_month_start())


def usage_between(organization, meter_key: str, *, start, end) -> int:
    """Counted usage in the half-open range ``[start, end)``.

    A display read for reporting windows; enforcement still reads
    ``usage_total`` (the calendar month the limit applies to).
    """

    return _counted_usage(organization, meter_key, start=start, end=end)


def quota_remaining(organization, meter_key: str) -> int | None:
    cap_limit, _source = _resolve_meter_limit(organization, meter_key)
    if cap_limit is None:
        return None
    used = usage_total(organization, meter_key)
    return max(0, cap_limit - used)


def meter_usage_state(organization, meter_key: str) -> dict[str, Any]:
    """The display read of one meter for the current enforcement month.

    Every number comes from the rules enforcement applies: the limit from
    ``_resolve_meter_limit`` and the usage from the same counting rule over the
    same server-UTC calendar month (``_month_start``), computed ONCE so ``used``
    and ``period_start`` describe one month. ``remaining`` is derived from this
    read's own ``used`` (never a second ``quota_remaining`` read, which would
    re-count and could straddle a month boundary) and clamps at 0.

    A meter whose capability is off the plan reads ``not_on_plan`` with limit 0
    and remaining 0: enforcement refuses it, so it must never read as
    unlimited (``None`` means unlimited to every legacy reader).

    ``meter_key`` must be a key of ``METER_TO_CAPABILITY``; anything else is a
    ``ValueError`` so a caller cannot read an unmetered key as unlimited.
    """

    capability = METER_TO_CAPABILITY.get(meter_key)
    if not capability:
        raise ValueError(f"unknown meter: {meter_key!r}")
    period_start = _month_start()
    resets_at = _next_month_start(period_start)
    used = _counted_usage(organization, meter_key, start=period_start)
    enabled = check(organization, capability)
    if enabled:
        cap_limit, source = _resolve_meter_limit(organization, meter_key)
    else:
        cap_limit, source = 0, METER_LIMIT_SOURCE_NOT_ON_PLAN
    remaining = None if cap_limit is None else max(0, cap_limit - used)
    return {
        "meter_key": meter_key,
        "enabled": enabled,
        "limit": cap_limit,
        "used": used,
        "remaining": remaining,
        "source": source,
        "period_start": period_start.isoformat(),
        "resets_at": resets_at.isoformat(),
    }


def assert_usage_available(organization, meter_key: str, *, quantity: int = 1) -> None:
    """Fail before external work when a metered capability cannot accept usage."""

    if quantity <= 0:
        raise ValueError("quantity must be positive")
    with transaction.atomic(
        using=current_tenant_db_alias()
    ):  # (51)+(30) RETIRED: licensing left the partition, so a `default` literal
        # here would hold the transaction on the shared database while the
        # unqualified select_for_update inside routed to the tenant alias, which is
        # in autocommit -- TransactionManagementError on every metered call. The
        # accessor makes the atomic and the statements one alias by construction.
        locked_organization = _lock_usage_organization(organization)
        _enforce_usage_quota(
            locked_organization,
            meter_key,
            quantity=quantity,
            enforce_quota=True,
        )


def assign_plan_version(organization, plan_version: PlanVersion) -> EntitlementSnapshot:
    subscription, _ = OrganizationSubscription.objects.update_or_create(
        organization=organization,
        defaults={
            "plan_version": plan_version,
            "status": OrganizationSubscription.Status.ACTIVE,
        },
    )
    return compile_entitlement_snapshot(organization, plan_version=subscription.plan_version)


def configure_local_uat_entitlement(
    organization,
    feature_key: str,
    *,
    monthly_limit: int | None = None,
) -> EntitlementSnapshot:
    """Enable one catalog feature through the licensing-owned local UAT service."""

    plan_version = get_default_plan_version()
    updated = PlanVersionFeature.objects.filter(
        plan_version=plan_version,
        feature__key=feature_key,
    ).update(enabled=True, monthly_limit=monthly_limit)
    if updated != 1:
        raise ValueError(f"Unknown licensing feature: {feature_key}")
    return assign_plan_version(organization, plan_version)


def configure_staging_benchmark_entitlement_override(
    organization,
    feature_key: str,
    *,
    environment: str,
    monthly_limit: int | None = None,
) -> EntitlementSnapshot:
    """Grant one existing tenant snapshot a bounded staging-only entitlement."""

    if str(environment or "").strip().lower() != "staging":
        raise RuntimeError("staging benchmark entitlement override requires staging")
    normalized_feature_key = str(feature_key or "").strip()
    if not normalized_feature_key:
        raise ValueError("feature_key is required")

    from licensing.models import Feature

    if not Feature.objects.filter(key=normalized_feature_key).exists():
        raise ValueError(f"Unknown licensing feature: {normalized_feature_key}")

    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        subscription = (
            OrganizationSubscription.objects.using(using)
            .select_for_update()
            .filter(organization=organization)
            .first()
        )
        snapshot = (
            EntitlementSnapshot.objects.using(using)
            .select_for_update()
            .filter(organization=organization)
            .first()
        )
        if subscription is None or snapshot is None:
            raise RuntimeError(
                "staging benchmark entitlement override requires existing licensing state"
            )
        original_subscription_id = subscription.id
        original_plan_version_id = subscription.plan_version_id
        if snapshot.plan_version_id != original_plan_version_id:
            raise RuntimeError("staging benchmark licensing state is inconsistent")

        features = dict(snapshot.features or {})
        limits = dict(snapshot.limits or {})
        sources = dict(snapshot.sources or {})
        features[normalized_feature_key] = True
        sources[normalized_feature_key] = "staging_benchmark_override"
        if monthly_limit is not None:
            limits[normalized_feature_key] = int(monthly_limit)
        snapshot.features = features
        snapshot.limits = limits
        snapshot.sources = sources
        snapshot.save(
            update_fields=["features", "limits", "sources", "compiled_at", "updated_at"]
        )
        snapshot.refresh_from_db(using=using)
        subscription.refresh_from_db(using=using)
        if (
            subscription.id != original_subscription_id
            or subscription.plan_version_id != original_plan_version_id
            or snapshot.plan_version_id != original_plan_version_id
            or not bool((snapshot.features or {}).get(normalized_feature_key))
            or str((snapshot.sources or {}).get(normalized_feature_key) or "")
            != "staging_benchmark_override"
        ):
            raise RuntimeError("staging benchmark entitlement override readback failed")
        return snapshot


def assign_plan_version_by_id(
    organization, plan_version_id: str
) -> tuple[EntitlementSnapshot, PlanVersion]:
    plan_version = PlanVersion.objects.filter(id=plan_version_id).first()
    if plan_version is None:
        raise ValueError("Plan version not found.")
    snapshot = assign_plan_version(organization, plan_version)
    return snapshot, plan_version


def record_usage(
    organization,
    meter_key: str,
    quantity: int = 1,
    *,
    metadata: dict | None = None,
    enforce_quota: bool = True,
) -> UsageEvent:
    """Compatibility writer for unattributed historical call sites.

    New runtime paths must use ``record_usage_outcome`` with a ``UsageContext``.
    """
    if quantity <= 0:
        raise ValueError("quantity must be positive")
    with transaction.atomic(
        using=current_tenant_db_alias()
    ):  # (51)+(30) retired -- see assert_usage_available
        locked_organization = _lock_usage_organization(organization)
        _enforce_usage_quota(
            locked_organization,
            meter_key,
            quantity=quantity,
            enforce_quota=enforce_quota,
        )
        event = UsageEvent.objects.create(
            organization=locked_organization,
            meter_key=meter_key,
            quantity=quantity,
            outcome=UsageEvent.Outcome.LEGACY,
            metadata=metadata or {},
        )
        from licensing.rollup import increment_usage_rollup

        increment_usage_rollup(
            locked_organization,
            meter_key,
            quantity,
            when=event.created_at,
        )
    return event


def _lock_usage_organization(organization):
    return organization.__class__.objects.select_for_update().get(pk=organization.pk)


def _enforce_usage_quota(
    organization,
    meter_key: str,
    *,
    quantity: int,
    enforce_quota: bool,
) -> None:
    capability = METER_TO_CAPABILITY.get(meter_key)
    if not enforce_quota or not capability:
        return
    remaining = quota_remaining(organization, meter_key)
    if remaining is not None and quantity > remaining:
        # Typed, not a bare PermissionError: a retry cannot clear a spent
        # meter, so the reporting boundary must not advertise one. The AI-token
        # meter gets its own frontend code; every other meter keeps one shared
        # code so a new meter does not silently inherit AI-token copy.
        raise UsageQuotaExceeded(
            f"Quota exceeded for {meter_key}: requested {quantity}, remaining {remaining}",
            meter_key=meter_key,
            reason_code=(
                "ai_token_quota_exhausted"
                if meter_key == METER_AI_TOKENS
                else "usage_quota_exhausted"
            ),
        )
    if not check(organization, capability):
        raise PermissionError(f"Capability disabled: {capability}")


def _assert_matching_retry(
    event: UsageEvent,
    *,
    context: UsageContext,
    quantity: int,
) -> None:
    expected = {
        "quantity": quantity,
        "actor_id": context.actor_id,
        "system_actor_reason": context.system_actor_reason,
        "module_key": context.module_key,
        "engine_key": context.engine_key,
        "capability_key": context.capability_key,
        "operation": context.operation,
    }
    conflicts = {
        field: (getattr(event, field), value)
        for field, value in expected.items()
        if getattr(event, field) != value
    }
    if conflicts:
        raise UsageIdempotencyConflict(
            f"usage idempotency key {context.idempotency_key!r} was reused with different data"
        )


def _assert_matching_context(event: UsageEvent, *, context: UsageContext) -> None:
    """Reject reuse of a retry key across attribution boundaries."""

    expected = {
        "actor_id": context.actor_id,
        "system_actor_reason": context.system_actor_reason,
        "module_key": context.module_key,
        "engine_key": context.engine_key,
        "capability_key": context.capability_key,
        "operation": context.operation,
    }
    if any(getattr(event, field) != value for field, value in expected.items()):
        raise UsageIdempotencyConflict(
            f"usage idempotency key {context.idempotency_key!r} was reused with different data"
        )


def _usage_event_for_key(*, organization, meter_key: str, idempotency_key: str):
    with _bind_task_organization_guc(getattr(organization, "id", organization)):
        return UsageEvent.objects.filter(
            organization=organization,
            meter_key=meter_key,
            idempotency_key=idempotency_key,
        ).first()


def reserve_usage(
    context: UsageContext,
    meter_key: str,
    *,
    quantity: int,
    metadata: dict | None = None,
    enforce_quota: bool = True,
) -> UsageReservation:
    """Consume quota before work and return whether this caller owns execution."""

    if quantity <= 0:
        raise ValueError("reserved usage quantity must be positive")

    def reservation_metadata(extra: dict | None = None) -> tuple[dict, str]:
        token = uuid.uuid4().hex
        return (
            {
                **dict(extra or {}),
                "reservation_token": token,
                "reservation_expires_at": (timezone.now() + timedelta(minutes=5)).isoformat(),
                "execution_started": False,
            },
            token,
        )

    with _bind_task_organization_guc(context.organization.id), transaction.atomic(
        using=current_tenant_db_alias()
    ):  # (51)+(30) retired -- see assert_usage_available
        locked_organization = _lock_usage_organization(context.organization)
        existing = _usage_event_for_key(
            organization=locked_organization,
            meter_key=meter_key,
            idempotency_key=context.idempotency_key,
        )
        if existing is not None:
            _assert_matching_context(existing, context=context)
            if existing.outcome == UsageEvent.Outcome.FAILED:
                _enforce_usage_quota(
                    locked_organization,
                    meter_key,
                    quantity=quantity,
                    enforce_quota=enforce_quota,
                )
                renewed_metadata, token = reservation_metadata(metadata)
                existing.quantity = quantity
                existing.outcome = UsageEvent.Outcome.RESERVED
                existing.metadata = renewed_metadata
                existing.save(update_fields=["quantity", "outcome", "metadata", "updated_at"])
                return UsageReservation(
                    event=existing,
                    should_execute=True,
                    reservation_token=token,
                )
            if existing.outcome not in {
                UsageEvent.Outcome.RESERVED,
                UsageEvent.Outcome.COMMITTED,
            }:
                raise UsageIdempotencyConflict(
                    f"usage key {context.idempotency_key!r} is already {existing.outcome}"
                )
            if existing.outcome == UsageEvent.Outcome.RESERVED:
                _assert_matching_retry(existing, context=context, quantity=quantity)
                current_metadata = dict(existing.metadata or {})
                expires_raw = str(current_metadata.get("reservation_expires_at") or "")
                try:
                    expires_at = timezone.datetime.fromisoformat(expires_raw)
                except ValueError:
                    expires_at = None
                if (
                    not current_metadata.get("execution_started")
                    and expires_at is not None
                    and expires_at <= timezone.now()
                ):
                    renewed_metadata, token = reservation_metadata(metadata)
                    existing.quantity = quantity
                    existing.metadata = renewed_metadata
                    existing.save(update_fields=["quantity", "metadata", "updated_at"])
                    return UsageReservation(
                        event=existing,
                        should_execute=True,
                        reservation_token=token,
                    )
            return UsageReservation(event=existing, should_execute=False)

        _enforce_usage_quota(
            locked_organization,
            meter_key,
            quantity=quantity,
            enforce_quota=enforce_quota,
        )
        event_metadata, token = reservation_metadata(metadata)
        event = UsageEvent.objects.create(
            organization=locked_organization,
            meter_key=meter_key,
            quantity=quantity,
            actor_id=context.actor_id,
            system_actor_reason=context.system_actor_reason,
            module_key=context.module_key,
            engine_key=context.engine_key,
            capability_key=context.capability_key,
            operation=context.operation,
            idempotency_key=context.idempotency_key,
            outcome=UsageEvent.Outcome.RESERVED,
            metadata=event_metadata,
        )
        return UsageReservation(event=event, should_execute=True, reservation_token=token)


def mark_usage_reservation_started(event_id, *, reservation_token: str) -> UsageEvent:
    """Make an acquired reservation non-reclaimable before provider execution.

    The event carries the organization but this signature does not, so the
    identity comes from the ambient organization context the worker substrate
    sets (the ``task_prerun`` receiver and the budgeting guard) and the
    bind-record-aware idiom upgrades it to a REAL bind. When no ambient identity
    exists the binder's blank-identity leg yields without binding; such a
    caller is not closed for the cutover and must supply an identity.
    """

    with _bind_task_organization_guc(get_current_organization_id()), transaction.atomic(
        using=current_tenant_db_alias()
    ):  # (51)+(30) retired -- see assert_usage_available
        event = UsageEvent.objects.select_for_update().get(pk=event_id)
        if event.outcome != UsageEvent.Outcome.RESERVED:
            raise UsageIdempotencyConflict(
                f"usage reservation {event.id} cannot start from {event.outcome}"
            )
        metadata = dict(event.metadata or {})
        if not reservation_token or metadata.get("reservation_token") != reservation_token:
            raise UsageIdempotencyConflict("usage reservation ownership token does not match")
        metadata["execution_started"] = True
        metadata["execution_started_at"] = timezone.now().isoformat()
        event.metadata = metadata
        event.save(update_fields=["metadata", "updated_at"])
        return event


def finalize_usage_reservation(
    event_id,
    *,
    quantity: int,
    metadata: dict | None = None,
) -> UsageEvent:
    """Transition one reservation to billable usage exactly once.

    The event carries the organization but this signature does not, so the
    identity comes from the ambient organization context the worker substrate
    sets and the bind-record-aware idiom upgrades it to a REAL bind. When no
    ambient identity exists the binder's blank-identity leg yields without
    binding; such a caller is not closed for the cutover and must supply an
    identity.
    """

    if quantity <= 0:
        raise ValueError("committed usage quantity must be positive")
    with _bind_task_organization_guc(get_current_organization_id()), transaction.atomic(
        using=current_tenant_db_alias()
    ):  # (51)+(30) retired -- see assert_usage_available
        initial = UsageEvent.objects.select_related("organization").get(pk=event_id)
        locked_organization = _lock_usage_organization(initial.organization)
        event = UsageEvent.objects.select_for_update().get(
            pk=event_id,
            organization=locked_organization,
        )
        if event.outcome == UsageEvent.Outcome.COMMITTED:
            if event.quantity != quantity:
                raise UsageIdempotencyConflict(
                    f"committed usage {event.id} has quantity {event.quantity}, not {quantity}"
                )
            return event
        if event.outcome != UsageEvent.Outcome.RESERVED:
            raise UsageIdempotencyConflict(
                f"usage reservation {event.id} cannot commit from {event.outcome}"
            )
        final_metadata = {**dict(event.metadata or {}), **dict(metadata or {})}
        if quantity > event.quantity:
            additional = quantity - event.quantity
            remaining = quota_remaining(locked_organization, event.meter_key)
            if remaining is not None and additional > remaining:
                final_metadata["quota_overage"] = additional - remaining
        event.quantity = quantity
        event.outcome = UsageEvent.Outcome.COMMITTED
        event.metadata = final_metadata
        event.save(update_fields=["quantity", "outcome", "metadata", "updated_at"])
        from licensing.rollup import increment_usage_rollup

        increment_usage_rollup(
            locked_organization,
            event.meter_key,
            quantity,
            when=event.created_at,
        )
        return event


def fail_usage_reservation(event_id, *, metadata: dict | None = None) -> UsageEvent:
    """Release quota only when the underlying work is known not to have happened."""

    with transaction.atomic(
        using=current_tenant_db_alias()
    ):  # (51)+(30) retired -- see assert_usage_available
        event = UsageEvent.objects.select_for_update().get(pk=event_id)
        if event.outcome == UsageEvent.Outcome.FAILED:
            return event
        if event.outcome != UsageEvent.Outcome.RESERVED:
            raise UsageIdempotencyConflict(
                f"usage reservation {event.id} cannot fail from {event.outcome}"
            )
        event.quantity = 0
        event.outcome = UsageEvent.Outcome.FAILED
        event.metadata = {**dict(event.metadata or {}), **dict(metadata or {})}
        event.save(update_fields=["quantity", "outcome", "metadata", "updated_at"])
        return event


def reconcile_expired_usage_reservations(*, limit: int = 500) -> int:
    """Release only expired reservations proven not to have started execution."""

    candidate_ids = list(
        UsageEvent.objects.filter(outcome=UsageEvent.Outcome.RESERVED)
        .order_by("created_at")
        .values_list("id", flat=True)[: max(1, int(limit))]
    )
    released = 0
    for event_id in candidate_ids:
        with transaction.atomic(
            using=current_tenant_db_alias()
        ):  # (51)+(30) retired -- see assert_usage_available
            event = UsageEvent.objects.select_for_update().get(pk=event_id)
            metadata = dict(event.metadata or {})
            if event.outcome != UsageEvent.Outcome.RESERVED:
                continue
            expires_raw = str(metadata.get("reservation_expires_at") or "")
            try:
                expires_at = timezone.datetime.fromisoformat(expires_raw)
            except ValueError:
                continue
            if expires_at > timezone.now():
                continue
            if metadata.get("execution_started"):
                if not metadata.get("reconciliation_required"):
                    metadata["reconciliation_required"] = True
                    metadata["reconciliation_required_at"] = timezone.now().isoformat()
                    event.metadata = metadata
                    event.save(update_fields=["metadata", "updated_at"])
                continue
            event.quantity = 0
            event.outcome = UsageEvent.Outcome.FAILED
            metadata["failure_reason"] = "reservation_lease_expired_before_execution"
            metadata["reconciled_at"] = timezone.now().isoformat()
            event.metadata = metadata
            event.save(update_fields=["quantity", "outcome", "metadata", "updated_at"])
            released += 1
    return released


def resolve_usage_reservation(
    event_id,
    *,
    outcome: str,
    receipt: str,
    quantity: int | None = None,
) -> UsageEvent:
    """Explicitly resolve an ambiguous started reservation from provider evidence."""

    if not str(receipt or "").strip():
        raise ValueError("provider or trace receipt is required")
    event = UsageEvent.objects.get(pk=event_id)
    metadata = {
        "reconciliation_receipt": str(receipt).strip(),
        "reconciliation_required": False,
        "reconciled_at": timezone.now().isoformat(),
    }
    if outcome == UsageEvent.Outcome.COMMITTED:
        return finalize_usage_reservation(
            event.id,
            quantity=int(quantity if quantity is not None else event.quantity),
            metadata=metadata,
        )
    if outcome == UsageEvent.Outcome.FAILED:
        return fail_usage_reservation(event.id, metadata=metadata)
    raise ValueError("outcome must be committed or failed")


def record_usage_outcome(
    context: UsageContext,
    meter_key: str,
    *,
    quantity: int,
    outcome: str = UsageEvent.Outcome.COMMITTED,
    metadata: dict | None = None,
    enforce_quota: bool = True,
) -> UsageEvent:
    """Atomically record one fully attributed, retry-safe usage outcome."""

    valid_outcomes = {
        UsageEvent.Outcome.PLANNED,
        UsageEvent.Outcome.COMMITTED,
        UsageEvent.Outcome.FAILED,
    }
    if outcome not in valid_outcomes:
        raise ValueError(f"unsupported non-legacy usage outcome: {outcome}")
    if outcome == UsageEvent.Outcome.COMMITTED and quantity <= 0:
        raise ValueError("committed usage quantity must be positive")
    if outcome in {UsageEvent.Outcome.PLANNED, UsageEvent.Outcome.FAILED} and quantity != 0:
        raise ValueError(f"{outcome} usage quantity must be zero")

    with _bind_task_organization_guc(context.organization.id), transaction.atomic(
        using=current_tenant_db_alias()
    ):  # (51)+(30) retired -- see assert_usage_available
        locked_organization = _lock_usage_organization(context.organization)
        existing = _usage_event_for_key(
            organization=locked_organization,
            meter_key=meter_key,
            idempotency_key=context.idempotency_key,
        )
        if existing is not None:
            _assert_matching_retry(existing, context=context, quantity=quantity)
            if existing.outcome != outcome:
                raise UsageIdempotencyConflict(
                    f"usage key {context.idempotency_key!r} is already {existing.outcome}"
                )
            return existing

        if outcome == UsageEvent.Outcome.COMMITTED:
            _enforce_usage_quota(
                locked_organization,
                meter_key,
                quantity=quantity,
                enforce_quota=enforce_quota,
            )

        event = UsageEvent.objects.create(
            organization=locked_organization,
            meter_key=meter_key,
            quantity=quantity,
            actor_id=context.actor_id,
            system_actor_reason=context.system_actor_reason,
            module_key=context.module_key,
            engine_key=context.engine_key,
            capability_key=context.capability_key,
            operation=context.operation,
            idempotency_key=context.idempotency_key,
            outcome=outcome,
            metadata=metadata or {},
        )
        if outcome == UsageEvent.Outcome.COMMITTED:
            from licensing.rollup import increment_usage_rollup

            increment_usage_rollup(
                locked_organization,
                meter_key,
                quantity,
                when=event.created_at,
            )
        return event
