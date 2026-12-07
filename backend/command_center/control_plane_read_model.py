"""Org-scoped reads of the control plane's own rows.

These are the reads the runtime event store needs to evaluate a policy or a
capacity request: which configuration is in force, which budget is in force, how
much of it is already spent today, and how many runs of an engine are live right
now.

EVERY READ RUNS UNDER A BOUND LEG. The rows live under the tenant's row-level
policy, so an unbound read is either empty (fail-closed) or another tenant's
(unbound advisory) -- and both of those would turn a present ACTIVE configuration
into ``missing_active_policy_configuration``, a refusal that names the wrong
cause. The queryset is evaluated INSIDE the leg for the same reason: a lazily
returned queryset would evaluate after the bind was released. None of these
bodies holds a provider, model or streaming wait, so a leg closes with its read.
"""

from __future__ import annotations

from typing import Any, Mapping

from django.db.models import Q
from django.utils import timezone

from .engine_run_lease import live_lease_q
from .models import CapacityBudget, EngineRun, FeatureFlag, PolicyConfiguration, PolicyDecision
from .tenant_binding import bound_organization_leg

__all__ = [
    "active_capacity_budget",
    "active_policy_configuration",
    "capacity_usage_today",
    "policy_decision_by_id",
    "running_engine_run_count",
    "runtime_behavior_flag",
    "runtime_feature_flags",
]


def active_policy_configuration(
    *,
    organization: Any,
    engine_key: str,
    policy_key: str,
) -> PolicyConfiguration | None:
    """The latest effective ACTIVE policy configuration for one engine."""

    now = timezone.now()
    with bound_organization_leg(organization):
        return (
            PolicyConfiguration.objects.filter(
                organization=organization,
                engine_key=engine_key,
                policy_key=policy_key,
                status=PolicyConfiguration.Status.ACTIVE,
            )
            .filter(Q(effective_at__isnull=True) | Q(effective_at__lte=now))
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .order_by("-version", "-created_at")
            .first()
        )


def active_capacity_budget(
    *,
    organization: Any,
    engine_key: str,
    budget_key: str,
) -> CapacityBudget | None:
    """The latest effective ACTIVE capacity budget for one engine."""

    now = timezone.now()
    with bound_organization_leg(organization):
        return (
            CapacityBudget.objects.filter(
                organization=organization,
                engine_key=engine_key,
                budget_key=budget_key,
                status=CapacityBudget.Status.ACTIVE,
            )
            .filter(Q(effective_at__isnull=True) | Q(effective_at__lte=now))
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .order_by("-version", "-created_at")
            .first()
        )


def policy_decision_by_id(*, organization: Any, decision_id: str) -> PolicyDecision | None:
    """One org-scoped policy decision by id."""

    if not decision_id:
        return None
    with bound_organization_leg(organization):
        return PolicyDecision.objects.filter(organization=organization, id=decision_id).first()


def running_engine_run_count(
    *,
    organization: Any,
    engine_key: str,
    exclude_run: EngineRun | None = None,
) -> int:
    """How many runs of ``engine_key`` hold a live place right now.

    ONLY A LIVE LEASE COUNTS. A RUNNING row left behind by a worker that died
    without running its ``finally`` (SIGKILL, OOM, eviction) must stop throttling
    the organization once its lease lapses; the stale-run reaper terminalizes it
    as well, and this read does not depend on that having run.
    """

    running_runs = EngineRun.objects.filter(
        organization=organization,
        engine_key=engine_key,
        status=EngineRun.Status.RUNNING,
    ).filter(live_lease_q())
    if exclude_run is not None and exclude_run.pk:
        running_runs = running_runs.exclude(pk=exclude_run.pk)
    with bound_organization_leg(organization):
        return running_runs.count()


def _positive_int(value: Any) -> int:
    try:
        parsed = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def capacity_usage_today(
    *,
    organization: Any,
    engine_key: str,
    budget_key: str,
    exclude_run: EngineRun | None = None,
    keys,
) -> dict[str, int]:
    """Sum today's ALLOWED capacity usage, per requested key, from decision rows.

    THE DECISIONS ARE THE CHARGE. They are never edited and never flipped off
    ALLOW, so the sum of today's ALLOW decisions is what was admitted. A number
    below zero is clamped at zero rather than signed: a negative usage is not a
    budget with room to spare, it is a bug report.

    NO RELEASE IS SUBTRACTED. The source tree mirrored releases into a capacity
    ledger owned by its approvals surface; this product has no approval-scheduling
    ledger, so there is no release to subtract and pretending otherwise would
    require inventing one.
    """

    usage = {str(key): 0 for key in keys}
    if not usage:
        return usage

    start_of_day = timezone.localtime(timezone.now()).replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )
    decisions = (
        PolicyDecision.objects.filter(
            organization=organization,
            engine_key=engine_key,
            policy_key=f"capacity_{budget_key}",
            policy_category="capacity",
            decision=PolicyDecision.Decision.ALLOW,
            created_at__gte=start_of_day,
        )
        .order_by("created_at")
        .only("output_summary")
    )
    if exclude_run is not None and exclude_run.pk:
        decisions = decisions.exclude(run=exclude_run)

    with bound_organization_leg(organization):
        for decision in decisions:
            output_summary = (
                decision.output_summary if isinstance(decision.output_summary, dict) else {}
            )
            requested_counts = output_summary.get("requested_counts")
            if not isinstance(requested_counts, Mapping):
                continue
            for key in usage:
                usage[key] += _positive_int(requested_counts.get(key, 0))
    return usage


def runtime_behavior_flag(
    *,
    organization: Any,
    flag_key: str,
    user: Any = None,
    target_type: str = FeatureFlag.TargetType.GLOBAL,
    target_key: str = "",
) -> FeatureFlag | None:
    """The selected organization/user runtime behaviour flag, or ``None``.

    SELECTION RULE: a flag row naming the USER wins over the organization-wide
    row, and within one shape the first row wins. That is what makes a per-user
    rollout expressible without a second table.
    """

    normalized_flag_key = str(flag_key or "").strip()
    normalized_target_type = str(target_type or FeatureFlag.TargetType.GLOBAL).strip()
    normalized_target_key = str(target_key or "").strip()
    if not organization or not normalized_flag_key:
        return None

    with bound_organization_leg(organization):
        flags = list(
            FeatureFlag.objects.filter(
                organization=organization,
                flag_key=normalized_flag_key,
                target_type=normalized_target_type,
                target_key=normalized_target_key,
            )
            .filter(Q(user__isnull=True) | Q(user=user))
            .select_related("user")
            .order_by("user_id")
        )
    selected = None
    for flag in flags:
        if flag.user_id:
            selected = flag
        elif selected is None:
            selected = flag
    return selected


def runtime_feature_flags(
    *,
    organization: Any,
    flag_keys: set[str],
    user: Any = None,
) -> list[FeatureFlag]:
    """Every canonical organization-wide runtime flag row for ``flag_keys``."""

    with bound_organization_leg(organization):
        return list(
            FeatureFlag.objects.filter(
                organization=organization,
                flag_key__in=set(flag_keys),
                target_type=FeatureFlag.TargetType.GLOBAL,
                target_key="",
            )
            .filter(Q(user__isnull=True) | Q(user=user))
            .select_related("user", "configured_by")
            .order_by("flag_key", "user_id")
        )
