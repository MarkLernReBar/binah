"""Bounded Celery beat entrypoints for durable task-outbox progress."""

from __future__ import annotations

import logging
import os
import time
from dataclasses import asdict, dataclass, replace
from typing import Any
from uuid import UUID

from django.utils import timezone

from asgiref.sync import async_to_sync
from celery import current_app, shared_task

from task_outbox.contracts import WorkLane
from task_outbox.drain import release_due
from task_outbox.envelope import MIGRATED_TASK_NAMES, publish_registered_ticket
from task_outbox.lane_capacity import LANE_CAPACITY, lane_capacity_for
from task_outbox.observability import (
    AsyncMetricSink,
    LoggingMetricSink,
    emit_drain_summary_best_effort,
    emit_tick_metrics,
)
from task_outbox.sweep import sweep_expired_work
from task_outbox.organization_read import (
    get_organization as get_command_center_organization_by_id,
    list_active_organization_refs,
)
from task_outbox.tenant_units import bound_organization_leg

DATABASE_ALIAS = "default"
DRAIN_LIMIT_PER_ORG_LANE = 25
SWEEP_LIMIT_PER_ORG = 100
# LANE_CAPACITY (the per-lane DEFAULT) and lane_capacity_for (the
# per-organization override resolver) live in task_outbox.lane_capacity.
# LANE_CAPACITY is imported above and stays importable from this module, which
# the capacitor and lanes CRM_IO release sites rely on.

#: Seconds a RELEASED ticket may wait for a worker to claim it before the
#: sweeper returns it to pending. 60s everywhere except HEAVY_RENDER: a render
#: holds a worker slot for minutes, so a ticket published while every render
#: slot is busy legitimately waits longer than that, and a lapse republishes it
#: (duplicate messages that later run for 0.03s and return None). This stays
#: true when an organization's HEAVY_RENDER capacity is above 1: each extra
#: released ticket waits for a free slot behind the others, so the lease must
#: cover several renders, not one. Kept far below the run lease, because a
#: ticket whose message was truly lost waits this long before recovery.
DEFAULT_RELEASE_LEASE_SECONDS = 60
RELEASE_LEASE_SECONDS = {
    WorkLane.HEAVY_RENDER: 3600,
}
logger = logging.getLogger(__name__)


def _emit_tick_best_effort(
    *,
    sink: AsyncMetricSink,
    organization_id: UUID,
    lane: WorkLane,
    duration: float,
    releases: int,
) -> None:
    try:
        async_to_sync(emit_tick_metrics)(
            sink=sink,
            cell=os.environ.get("TASK_OUTBOX_CELL", "default"),
            organization=organization_id,
            lane=lane.value,
            tick_duration=duration,
            tick_releases=releases,
            observed_at=timezone.now(),
        )
    except Exception:
        logger.warning("task-outbox tick metric emission failed", exc_info=True)


@dataclass(frozen=True, slots=True)
class DrainHeartbeat:
    organizations: int = 0
    lanes: int = 0
    released: int = 0
    published: int = 0
    #: Organizations whose drain raised and was contained by the per-org guard
    #: in :func:`drain_registered_work`. Caught exceptions only; an unbindable
    #: tenant is a skip. Appended LAST so the existing keys keep their order.
    failed: int = 0

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class SweepHeartbeat:
    organizations: int = 0
    scanned: int = 0
    released_recovered: int = 0
    running_retried: int = 0
    poisoned: int = 0
    #: Organizations whose recovery raised and was contained by the per-org
    #: guard in :func:`sweep_expired_registered_work`. Counts CAUGHT EXCEPTIONS
    #: ONLY -- an unbindable tenant is a skip, not a failure, and conflating the
    #: two would destroy the distinction an operator needs (a control plane that
    #: cannot answer versus recovery that is actually broken). Appended LAST so
    #: the four pre-existing keys keep their order in ``to_dict()``. A log-only
    #: handler would leave a cell-wide recovery failure invisible in the one
    #: artifact an operator reads -- which is how the defect this slice repairs
    #: ran five days undetected.
    failed: int = 0

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


def drain_registered_work(
    *,
    celery_app: Any = current_app,
    metric_sink: AsyncMetricSink | None = None,
    organization_slugs: tuple[str, ...] | None = None,
) -> DrainHeartbeat:
    """Release and publish a bounded batch for each active org/lane cell."""

    organizations = 0
    lanes = 0
    released = 0
    published = 0
    failed = 0
    sink = metric_sink or LoggingMetricSink()
    for ref in list_active_organization_refs(slugs=organization_slugs):
        # PER-ORGANIZATION ISOLATION, mirroring sweep_expired_registered_work.
        # One tenant's failure (for example a dangling ``authority_ref`` that
        # raises InvalidAuthorityBinding while a ticket is released) used to
        # abort the whole tick, so every organization ordered after it was
        # drained only occasionally. The guard opens before the organization
        # load and binding resolve so those are contained too.
        #
        # ``except Exception``, never ``BaseException``: Celery retry signals
        # derive from BaseException so control flow passes through here.
        # REPORT, DO NOT REPAIR: the failing ref is logged with its traceback
        # (which names the exception class); no outbox row is deleted or
        # mutated. A row whose publish failed stays ``released`` with a finite
        # lease and the sweeper returns it to pending after expiry.
        org_lanes = 0
        org_released = 0
        org_published = 0
        try:
            organization = get_command_center_organization_by_id(str(ref["id"]))
            # ONE ALIAS AND ONE DATABASE. ``DATABASE_ALIAS`` is the configured
            # alias every statement and every published ticket uses; there is no
            # per-tenant database to resolve and no routing reference to stamp.
            using = DATABASE_ALIAS
            for lane in LANE_CAPACITY:
                started_at = time.monotonic()
                org_lanes += 1
                tickets = release_due(
                    organization=organization,
                    lane=lane,
                    # The org override (or the lane default). The publisher
                    # resolves it through the same function.
                    capacity_k=lane_capacity_for(organization, lane),
                    limit=DRAIN_LIMIT_PER_ORG_LANE,
                    using=using,
                    allowed_task_names=MIGRATED_TASK_NAMES,
                    release_lease_seconds=RELEASE_LEASE_SECONDS.get(
                        lane, DEFAULT_RELEASE_LEASE_SECONDS
                    ),
                )
                org_released += len(tickets)
                for ticket in tickets:
                    publish_registered_ticket(ticket, celery_app=celery_app)
                    org_published += 1
                _emit_tick_best_effort(
                    sink=sink,
                    organization_id=organization.pk,
                    lane=lane,
                    duration=time.monotonic() - started_at,
                    releases=len(tickets),
                )
        except Exception as exc:
            logger.error(
                # ERROR, not WARNING: this containment hid the staging incident
                # where one misbound row rolled back its whole lane batch every
                # tick. A WARNING with no class name was ambient noise. The
                # class and the ref make the failure actionable.
                "task-outbox drain failed for organization ref %s (%s); "
                "continuing with the remaining organizations this tick "
                "(rows untouched)",
                ref,
                type(exc).__name__,
                exc_info=True,
            )
            failed += 1
            lanes += org_lanes
            released += org_released
            published += org_published
            continue
        organizations += 1
        lanes += org_lanes
        released += org_released
        published += org_published
    return DrainHeartbeat(organizations, lanes, released, published, failed)


def sweep_expired_registered_work(
    *,
    organization_slugs: tuple[str, ...] | None = None,
) -> SweepHeartbeat:
    """Recover a bounded expired batch for every active organization.

    ``organization_slugs`` confines the pass the same way it confines
    :func:`drain_registered_work`; ``None`` (the beat task) sweeps every
    active organization.
    """

    totals = SweepHeartbeat()
    for ref in list_active_organization_refs(slugs=organization_slugs):
        # PER-ORGANIZATION ISOLATION. One tenant's recovery failure used to
        # abort the whole 30-second tick, so every organization ORDERED AFTER
        # the failing one silently stopped recovering expired leases
        # cell-wide. The guard opens HERE -- before the identifier parse -- so it
        # also contains a malformed roster id and a raising binding resolve; a
        # bind failure that escaped would still abort the tick.
        #
        # ``except Exception``, never bare ``except:`` and never
        # ``BaseException``: ``task_outbox.celery._OutboxRetrySignal`` derives
        # from ``BaseException`` precisely so control-flow signals pass through
        # handlers like this one.
        try:
            organization_id = UUID(str(ref["id"]))
            # Flag OFF: byte-identical — recover on the trusted "default" alias.
            # Flag ON: recover this tenant's expired leases on its OWN database
            # alias; an unbindable tenant is skipped for this tick. The sweeper
            # publishes no tickets, so it needs no reference — only the alias.
            using = DATABASE_ALIAS
            # BIND THE ORGANIZATION, OUTSIDE THE ATOMIC. ``sweep_expired_work``
            # opens its own transaction, and the widest placement is what
            # guarantees every statement inside it -- including the FK validation
            # behind ``TaskOutboxDeadLetter.full_clean()``, which ignores
            # ``using=`` because Django resolves it through the router -- reads
            # under this tenant's ``app.org_id``.
            with bound_organization_leg(organization_id, using=using):
                result = sweep_expired_work(
                    organization_id=organization_id,
                    using=using,
                    limit=SWEEP_LIMIT_PER_ORG,
                )
        except Exception as exc:
            logger.error(
                # The whole ref, not ``ref["id"]``: the identifier parse is
                # itself inside this guard, so a malformed ref must not make the
                # log line raise. The refs carry an org id and a subdomain and no
                # secret. ERROR with the class name: this same guard hid a
                # data-integrity alarm as ambient WARNING noise before.
                "task-outbox lease recovery failed for organization ref %s (%s); "
                "continuing with the remaining organizations this tick",
                ref,
                type(exc).__name__,
                exc_info=True,
            )
            totals = replace(totals, failed=totals.failed + 1)
            continue
        totals = SweepHeartbeat(
            organizations=totals.organizations + 1,
            scanned=totals.scanned + result.scanned,
            released_recovered=totals.released_recovered + result.released_recovered,
            running_retried=totals.running_retried + result.running_retried,
            poisoned=totals.poisoned + result.poisoned,
            failed=totals.failed,
        )
    return totals


@shared_task(name="task_outbox.drain_registered_work")
def drain_registered_work_task() -> dict[str, int]:
    # The cell-level ops summary (Platform Ops Events P1b) is sent HERE, on the
    # beat path only, and only after the drain returns. research_engine calls
    # drain_registered_work() inline for one slug; a summary inside that function
    # would let those calls keep the NO_TICK page green while beat is dead. A
    # drain that raises sends nothing, so it pages too. Gauges come from the
    # returned payload, never from heartbeat attributes.
    started_at = time.monotonic()
    payload = drain_registered_work().to_dict()
    emit_drain_summary_best_effort(summary=payload, duration_seconds=time.monotonic() - started_at)
    return payload


@shared_task(name="task_outbox.sweep_expired_work")
def sweep_expired_work_task() -> dict[str, int]:
    return sweep_expired_registered_work().to_dict()


# Re-exported (not called directly from this module) purely so Celery's
# app.autodiscover_tasks() -- which imports each installed app's `tasks` module --
# also registers the schedule-dispatcher and ready-queue admission tasks defined in
# their own modules. Imported last to avoid a cycle: those modules import
# LoggingMetricSink from task_outbox.observability, not from here.
#
# THERE IS NO DLQ RECONCILER IN THIS PRODUCT. The source had one that read SQS
# dead-letter queues with boto3 and requeued them; Binah's broker is Redis, so
# there is no SQS DLQ to read and nothing to requeue from. A dead delivery here is
# a ``TaskOutboxDeadLetter`` row -- durable, queryable, and the thing an operator
# acts on -- not a message on a queue nobody drains.
from task_outbox.dispatcher import (  # noqa: E402, F401
    backstop_scan_shard_task,
    schedule_fanout_shard_task,
    sweep_due_schedule_task,
)

# publisher.py is imported as a MODULE, not `from ... import consume_ready_envelope`.
# Unlike its two siblings above, publisher.py imports back from this module
# (DATABASE_ALIAS/DRAIN_LIMIT_PER_ORG_LANE/RELEASE_LEASE_SECONDS), so the two form a
# cycle. Importing a *name* out of it only works when `tasks` is imported
# first -- which Celery's autodiscovery happens to do, but anything importing
# `task_outbox.publisher` directly (a test, a management command) would hit
# "cannot import name ... from partially initialized module". Binding the
# module object performs no attribute access, so it resolves in either order
# while still executing publisher.py and registering its @shared_task.
import task_outbox.publisher  # noqa: E402, F401
