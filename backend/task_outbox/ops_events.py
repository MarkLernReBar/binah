"""Ops events for the durable task-outbox scheduler (Platform Ops Events, P1b).

``core`` imports this module through ``autodiscover_modules("ops_events")``.

TWO SOURCES FEED THESE EVENTS.

* :class:`task_outbox.observability.LoggingMetricSink` routes an allowlist of
  typed scheduler metric points here, one literal event name per metric
  (:data:`ROUTED_METRIC_EVENTS`). The metric's ``status_or_reason`` becomes
  ``event.outcome``; the metric's lane becomes ``attrs.lane``. The per-(org,
  lane) drain tick points and ``admission_outcome=admitted`` are NOT routed:
  they fire every 5 s per org per lane, so they stay on the existing plaintext
  line and ops volume does not grow with the tenant count.
* ``drain_registered_work_task`` (the BEAT path only) emits one cell-level
  summary per drain run: :data:`TICK_HEARTBEAT`, :data:`TICK_RELEASES` and
  :data:`TICK_DURATION`. The NO_TICK page watches the heartbeat.

The census (P2) runs :data:`DUE_AGE_CHECK` once per tenant; its gauge feeds the
DUE_WITHOUT_RELEASE composite page together with :data:`TICK_RELEASES`.

Outcomes are dimensions, so every declared set is taken from the emit sites and
pinned by ``task_outbox/tests/test_ops_event_routing.py``.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Callable, Mapping
from uuid import UUID

from django.db.models import Min

from task_outbox.ops_contract import (
    OpsEvent,
    StateCheck,
    emit_ops_event,
    register_event,
    register_state_check,
)

logger = logging.getLogger(__name__)

OWNER = "core_platform"
RUNBOOK_TICK_HEARTBEAT = "docs/runbooks/ops/task_outbox.tick_heartbeat.md"
RUNBOOK_DUE_AGE = "docs/runbooks/ops/task_outbox.due_age.md"


#: ``admission_outcome`` reasons routed to ops. ``admitted`` is deliberately
#: absent: it is the high-volume success record and stays on the plaintext line.
ROUTED_ADMISSION_OUTCOMES = (
    "rejected",
    "deferred",
    "no_tenant_profile",
    "fanout_tenant_not_colocated",
    "fanout_organization_scope_conflict",
    "fanout_tenant_connection_refused",
    "fanout_family_error",
    "backstop_organization_scope_conflict",
)

# ------------------------------------------------------------ cell drain summary

TICK_HEARTBEAT = register_event(
    OpsEvent(
        name="task_outbox.tick_heartbeat",
        owner=OWNER,
        description=(
            "One per beat-driven drain run (every 5 s), cell level. Missing for "
            "60 s (2 of 2 minutes) pages: Celery beat or the dispatch worker is down. "
            "Gauge 'organizations' is how many tenants the run drained."
        ),
        outcomes=("ok",),
        audience="page",
        gauges=("organizations",),
        fields=("lanes", "failed", "published"),
        runbook=RUNBOOK_TICK_HEARTBEAT,
    )
)
TICK_RELEASES = register_event(
    OpsEvent(
        name="task_outbox.tick_releases",
        owner=OWNER,
        description=(
            "Tickets released by one beat-driven drain run, cell level. Its 300 s "
            "sum is one leg of the DUE_WITHOUT_RELEASE composite page."
        ),
        outcomes=("released",),
        gauges=("count",),
    )
)
TICK_DURATION = register_event(
    OpsEvent(
        name="task_outbox.tick_duration",
        owner=OWNER,
        description="Wall time of one beat-driven drain run, cell level.",
        outcomes=("duration",),
        gauges=("seconds",),
    )
)

# ---------------------------------------------------- routed scheduler metrics

FANOUT_SHARD_HEARTBEAT = register_event(
    OpsEvent(
        name="task_outbox.fanout_shard_heartbeat",
        owner=OWNER,
        description="A schedule fan-out shard reached one tenant (per tenant per run).",
        outcomes=("heartbeat",),
        fields=("lane",),
    )
)
BACKSTOP_SHARD_HEARTBEAT = register_event(
    OpsEvent(
        name="task_outbox.backstop_shard_heartbeat",
        owner=OWNER,
        description="The hourly backstop scan reached one tenant.",
        outcomes=("heartbeat",),
        fields=("lane",),
    )
)
ADMISSION_OUTCOME = register_event(
    OpsEvent(
        name="task_outbox.admission_outcome",
        owner=OWNER,
        description=(
            "A ready envelope or fan-out family was not admitted (rejected, deferred, "
            "or skipped for a named tenant fault). Admitted envelopes are not sent."
        ),
        outcomes=ROUTED_ADMISSION_OUTCOMES,
        fields=("lane",),
    )
)
GLOBAL_WORK_NOT_ALLOWLISTED = register_event(
    OpsEvent(
        name="task_outbox.global_work_not_allowlisted",
        owner=OWNER,
        description="Due global work left pending by the release-time allowlist re-check.",
        outcomes=("not_allowlisted",),
        gauges=("count",),
        fields=("lane",),
    )
)

#: Metric name -> the event it is routed to. Only these metrics leave the
#: plaintext line. The emit call for each is a literal in observability.py.
ROUTED_METRIC_EVENTS: dict[str, str] = {
    "fanout_shard_heartbeat": FANOUT_SHARD_HEARTBEAT.name,
    "backstop_shard_heartbeat": BACKSTOP_SHARD_HEARTBEAT.name,
    "admission_outcome": ADMISSION_OUTCOME.name,
    "global_work_not_allowlisted": GLOBAL_WORK_NOT_ALLOWLISTED.name,
}

# ------------------------------------------------------------------- routing

#: One callable per routed metric, each with a LITERAL event name, because the
#: ops-events guard refuses a computed name. Keys must equal ROUTED_METRIC_EVENTS.
_ROUTES: dict[str, Callable[..., bool]] = {
    "fanout_shard_heartbeat": lambda **kw: emit_ops_event(
        "task_outbox.fanout_shard_heartbeat", **kw
    ),
    "backstop_shard_heartbeat": lambda **kw: emit_ops_event(
        "task_outbox.backstop_shard_heartbeat", **kw
    ),
    "admission_outcome": lambda **kw: emit_ops_event("task_outbox.admission_outcome", **kw),
    "global_work_not_allowlisted": lambda **kw: emit_ops_event(
        "task_outbox.global_work_not_allowlisted", **kw
    ),
}

#: Count metrics whose value is a magnitude, not an occurrence. They carry a
#: ``count`` gauge; every other routed metric is a plain counter line.
_COUNT_GAUGE_METRICS = frozenset({"global_work_not_allowlisted"})


def _is_routed(point: Any) -> bool:
    if point.name not in _ROUTES:
        return False
    if point.name == "admission_outcome":
        return point.dimensions.status_or_reason in ROUTED_ADMISSION_OUTCOMES
    return True


def _route_kwargs(point: Any) -> dict[str, Any]:
    reason = point.dimensions.status_or_reason
    kwargs: dict[str, Any] = {"outcome": reason, "lane": point.dimensions.lane}
    if point.name in _COUNT_GAUGE_METRICS:
        kwargs["gauge"] = {"name": "count", "value": int(point.value), "unit": "Count"}
    return kwargs


def route_metric_point(point: Any) -> bool:
    """Write ``point`` as an ops event. True only when the emitter wrote it.

    False for a metric that is not routed, and for an emit the emitter refused
    (it returns False outside strict mode); the sink then writes its plaintext
    line. The metric's own ``cell`` is dropped: ``cell.id`` comes from
    ``settings.CELL_ID`` in the emitter.

    A GLOBAL-scoped point carries no organization. Passing no organization is
    not enough, because the emitter falls back to the ambient bound org; the
    ambient org is cleared (and restored) around the call instead.
    """

    if not _is_routed(point):
        return False
    from task_outbox.contracts import GLOBAL_WORK_ORGANIZATION_ID
    from tenancy.context import organization_scope

    route = _ROUTES[point.name]
    kwargs = _route_kwargs(point)
    if point.dimensions.organization == GLOBAL_WORK_ORGANIZATION_ID:
        with organization_scope(organization_id=None):
            return route(**kwargs) is True
    return route(organization_id=str(point.dimensions.organization), **kwargs) is True


def emit_drain_summary(*, summary: Mapping[str, Any], duration_seconds: float) -> bool:
    """The cell-level drain summary: heartbeat, releases, duration.

    Called ONLY from the beat task. The slug-scoped inline drains research_engine
    runs must never heartbeat, or a dead beat would look alive. True when every
    line was written; the caller writes a plaintext fallback line otherwise.
    The lines are cell level, so the ambient org (if any) is cleared around them.
    """

    from tenancy.context import organization_scope

    with organization_scope(organization_id=None):
        heartbeat = emit_ops_event(
            "task_outbox.tick_heartbeat",
            outcome="ok",
            gauge={
                "name": "organizations",
                "value": int(summary.get("organizations", 0)),
                "unit": "Count",
            },
            lanes=int(summary.get("lanes", 0)),
            failed=int(summary.get("failed", 0)),
            published=int(summary.get("published", 0)),
        )
        releases = emit_ops_event(
            "task_outbox.tick_releases",
            outcome="released",
            gauge={"name": "count", "value": int(summary.get("released", 0)), "unit": "Count"},
        )
        duration = emit_ops_event(
            "task_outbox.tick_duration",
            outcome="duration",
            gauge={"name": "seconds", "value": float(duration_seconds), "unit": "Seconds"},
        )
    return heartbeat is True and releases is True and duration is True


# ------------------------------------------------------------------- census

DUE_AGE = register_event(
    OpsEvent(
        name="task_outbox.due_age",
        owner=OWNER,
        description=(
            "Census gauge: age in seconds of a tenant's oldest due, unreleased "
            "durable row on a non-interactive lane that has free capacity (in-flight "
            "rows with an unexpired lease below lane capacity). Sent only when > 0. "
            "With zero cell releases over 300 s it pages DUE_WITHOUT_RELEASE."
        ),
        outcomes=("observed",),
        audience="page",
        gauges=("oldest_due_age_s",),
        runbook=RUNBOOK_DUE_AGE,
    )
)


def _lane_capacities(organization_id: str, *, alias: str) -> dict[Any, int]:
    """This tenant's release capacity per drained lane, from its own settings.

    The organization row is read with the drain's own loader, unqualified, so
    ``tenancy.routers.TenantTierRouter`` sends it to ``current_tenant_db_alias()``
    (``users`` is not a pinned label). Inside the census unit that IS ``alias``:
    ``default`` for a shared-tier tenant (and at flag-off), the tenant's own
    database or shard otherwise. The SAVEPOINT is therefore opened on ``alias``,
    the connection the read actually uses: a failed statement there would
    otherwise poison the census runner's whole tenant unit. It opens no tenant
    unit of its own. On any failure the lane defaults are used.

    On a dedicated tenant the capacity comes from THAT database's copy of the
    organization row, which can differ from the copy on ``default`` that the
    drain reads when it releases work.
    """

    from django.db import transaction

    from task_outbox.lane_capacity import LANE_CAPACITY, lane_capacity_for
    from task_outbox.organization_read import get_organization as get_command_center_organization_by_id

    try:
        with transaction.atomic(using=alias):
            organization = get_command_center_organization_by_id(organization_id)
        return {lane: lane_capacity_for(organization, lane) for lane in LANE_CAPACITY}
    except Exception as exc:  # noqa: BLE001 - defaults beat a census leg that aborts
        # Not silent: a tenant whose override is above the default would look
        # full sooner, hiding a stall on its extra slots. Id and class only --
        # the message could carry row content.
        logger.warning(
            "task-outbox due-age check could not read lane capacity for organization %s "
            "(%s); using lane defaults",
            organization_id,
            type(exc).__name__,
        )
        return dict(LANE_CAPACITY)


class DueAgeCheckUnboundError(RuntimeError):
    """The due-age check ran outside a tenant unit bound to its organization."""


def _require_bound_to(organization_id: str) -> None:
    """Raise unless the ambient tenant is exactly ``organization_id``.

    An unbound or wrongly bound read of the fail-closed outbox table returns no
    rows without raising, which this check would report as a healthy 0: leg 1 of
    DUE_WITHOUT_RELEASE would go silent forever. Raising turns that into the
    census's ``errored`` count, which pages.
    """

    from tenancy.context import get_current_organization_id

    bound = get_current_organization_id()
    try:
        matches = bound is not None and UUID(str(bound)) == UUID(str(organization_id))
    except (TypeError, ValueError, AttributeError):
        matches = False
    if not matches:
        raise DueAgeCheckUnboundError("due_age check called outside its tenant unit")


def oldest_due_age_seconds(*, alias: str, organization_id: str, now: datetime) -> int:
    """Seconds the oldest due work has waited on a lane that has FREE capacity.

    For each non-interactive lane: the oldest pending/retry_pending row whose
    ``available_at`` has passed. A lane is left out when its in-flight rows
    (released or running) WITH AN UNEXPIRED LEASE at ``now`` fill its capacity
    (``lane_capacity_for``): healthy long-running work, such as a render longer
    than 300 s on a capacity-1 lane, is the lane working as designed, not a
    stall. Rows whose lease has expired do NOT count as in flight: a worker that
    died mid-task leaves exactly that, and counting it would hide the stall this
    check exists to page. 0 when no lane with free capacity has due work.

    CALLER CONTRACT (the P2 census runner owns it): run ONLY inside a tenant
    unit bound to ``organization_id`` on ``alias`` (``tenant_database_unit``).
    ``task_outbox_taskoutbox`` is fail-closed under RLS, so an unbound or
    wrongly bound read would return no rows WITHOUT raising, and 0 means
    "healthy". So this function REFUSES: it raises
    :class:`DueAgeCheckUnboundError` unless the ambient organization is exactly
    ``organization_id``, and the census counts that as ``errored``, which pages.

    Two reads, both index-backed and capped by the census ``statement_timeout``:
    in-flight rows through (organization, status, lease_expires_at), and due
    rows through ``taskout_due_tenant_lane_idx`` (organization, lane, status,
    ...), which scans the tenant's due rows rather than seeking one.
    """

    _require_bound_to(organization_id)

    from django.db.models import Count

    from task_outbox.contracts import WorkLane, WorkStatus
    from task_outbox.models import TaskOutbox

    rows = TaskOutbox.objects.using(alias).filter(organization_id=organization_id)
    oldest_by_lane = {
        entry["lane"]: entry["oldest"]
        for entry in rows.filter(
            status__in=(WorkStatus.PENDING, WorkStatus.RETRY_PENDING),
            available_at__lte=now,
        )
        .exclude(lane=WorkLane.INTERACTIVE)
        .order_by()
        .values("lane")
        .annotate(oldest=Min("available_at"))
    }
    if not oldest_by_lane:
        return 0
    in_flight = {
        entry["lane"]: entry["n"]
        for entry in rows.filter(
            status__in=(WorkStatus.RELEASED, WorkStatus.RUNNING),
            lease_expires_at__gt=now,
            lane__in=list(oldest_by_lane),
        )
        .order_by()
        .values("lane")
        .annotate(n=Count("id"))
    }
    capacities = _lane_capacities(organization_id, alias=alias)
    waiting = [
        oldest
        for lane, oldest in oldest_by_lane.items()
        if in_flight.get(lane, 0) < capacities.get(WorkLane(lane), 1)
    ]
    if not waiting:
        return 0
    return max(0, int((now - min(waiting)).total_seconds()))


DUE_AGE_CHECK = register_state_check(
    StateCheck(
        name="oldest_due_age_s",
        owner=OWNER,
        description="Oldest due, unreleased durable outbox row per tenant (seconds).",
        event=DUE_AGE.name,
        run=oldest_due_age_seconds,
        unit="Seconds",
    )
)
