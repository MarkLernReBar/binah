"""Command Center's scheduled entrypoints.

Two jobs live here, and both are driven by name from
``task_outbox.beat_registry`` (the alert sweep) or from the TaskOutbox schedule
registry (the engine-run reaper):

``reap_stale_engine_runs_for_organization``
    Terminalizes one tenant's abandoned RUNNING engine runs. A worker killed
    without running its ``finally`` leaves the row live, and a live row holds a
    concurrency place against the tenant forever; the reaper is what gives that
    place back.

``materialize_alert_deliveries`` / ``dispatch_alert_deliveries`` /
``dispatch_queued_alert_deliveries``
    Turn one alert event into delivery rows, then transport them. The queued
    sweep is the beat entry: an alert row that was written but never transported
    is invisible until something walks the queue.

WHAT THE SOURCE TREE HAD HERE AND THIS FILE DOES NOT: the CRM sender-departure
reconciler, the data-movement expectation evaluators and the ``sweep_*`` monitor
jobs. Each one reads a surface this product does not ship. A task kept "in case"
would fail on its first fire, every fire, and the failure would be a task nobody
owns.
"""

from __future__ import annotations

import logging

from django.conf import settings

from celery import shared_task

from command_center.alert_delivery_dispatch import (
    dispatch_alert_deliveries,
    dispatch_queued_alert_deliveries,
)
from command_center.models import AlertEvent
from command_center.runtime_service import materialize_alert_deliveries
from task_outbox.celery import SegmentedTaskOutboxTask
from task_outbox.contracts import WorkLane
from task_outbox.organization_read import (
    get_organization as get_command_center_organization_by_id,
)
from task_outbox.tenant_units import tenant_database_unit
from tenancy.connection_manager import current_tenant_db_alias

logger = logging.getLogger(__name__)

@shared_task(
    name="command_center.tasks.reap_stale_engine_runs_for_organization",
    base=SegmentedTaskOutboxTask,
    lane=WorkLane.BEAT_FANOUT,
    max_retries=2,
)
def reap_stale_engine_runs_for_organization(*, organization_id: str) -> dict:
    """Terminalize one tenant's abandoned RUNNING engine runs, on a schedule.

    Driven by the TaskOutbox schedule registry
    (``command_center.schedule_families.STALE_ENGINE_RUN_REAP_SCHEDULE_FAMILY``),
    one row per organization per hourly bucket.

    ``organization_id`` is REQUIRED. The registry fans out one tenant at a time
    and invokes this inside that tenant's scope, so this leaf calls the
    PER-ORGANIZATION reaper and never the cross-organization aggregate
    ``engine_run_reaper.reap_stale_engine_runs``, which is the management
    command's entry point. A cross-organization call here would not silently
    cross tenants -- ``tenant_database_unit`` refuses a caller already holding a
    different organization's context -- but it would LOOK GREEN while reaping
    exactly one tenant.

    BASE CLASS IS A CORRECTNESS REQUIREMENT, NOT A PREFERENCE, and the same is
    true of registering the name in ``SEGMENTED_MIGRATED_TASK_NAMES``. The reaper
    opens its OWN ``tenant_database_unit``. Under the plain TaskOutboxTask base
    this body would run inside ONE outer ``transaction.atomic`` whose GUC was
    bound once and never rebound, so that nested unit is a savepoint of the same
    transaction and its exit-unbind lands on the OUTER transaction: today, flag
    off, ``clear_current_organization()`` sits in an outer ``finally`` that is not
    flag-gated at all and would destroy the organization contextvar mid-delivery;
    and once ``TENANT_RLS_ENABLED`` is on, the empty ``app.org_id`` written on
    exit blinds the post-run outbox fence under its fail-closed policy, so the
    sweep's own row never completes and redelivers forever. Under
    ``SegmentedTaskOutboxTask`` this body runs OUTSIDE any transaction and each
    post-run fence opens a fresh unit and re-forces the GUC. Do NOT go looking
    for a guard that catches the plain base here: the BEAT_FANOUT row lease is
    well under ``MAX_OPEN_TRANSACTION_LEASE_SECONDS``, so the class-definition
    check never fires on this task.

    ORDERING INSIDE THIS BODY IS LOAD BEARING. The organization is resolved and
    the flag and bound are read BEFORE the reaper call, because the reaper's unit
    CLEARS the ambient organization contextvar on exit rather than restoring the
    value ``SegmentedTaskOutboxTask`` set before ``run()``. Any
    ambient-scoped ORM work after that call would silently widen.

    APPLY IS READ HERE, AT EXECUTION TIME -- never a task kwarg, never a default
    argument, and never baked into the durable payload. See
    ``_build_stale_engine_run_reap_payload`` for why. ``binah.settings``
    arms ``COMMAND_CENTER_ENGINE_RUN_REAP_APPLY`` by default (``True``), with
    ``COMMAND_CENTER_ENGINE_RUN_REAP_APPLY=false`` as the live kill switch, while
    the ``getattr`` fallback here stays fail-closed (``False``) so an unconfigured
    minimal settings object cannot arm itself by the mere absence of the attribute.

    WHY THE SUMMARY CARRIES SIX COUNTERS AND NOT THREE. For a WRITING sweep,
    "a row existed" is not "the write horizon is healthy": a report-only tick, a
    wholly blind tick whose tenant bind was refused, and a genuinely clean tick
    all produce ``scanned=0, reaped=0``. ``apply``, ``tenant_bind_failures`` and
    ``settle_failed_count`` are what separate them. ``scanned`` and
    ``held_back_count`` are reported SEPARATELY for a second reason: held-back
    rows count toward ``scanned`` and consume the per-tick limit slice on every
    tick without ever clearing, so a cohort of pinned oldest rows would
    head-of-line block the window forever. ``held_back_count == scanned ==
    limit`` holding across ticks is that wedge, visible.
    """

    from command_center import engine_run_reaper

    if not organization_id:
        raise ValueError(
            "reap_stale_engine_runs_for_organization requires organization_id: the "
            "schedule registry delivers one organization per row and this leaf "
            "must never widen to every tenant"
        )

    organization = get_command_center_organization_by_id(organization_id)
    # Read before the reaper call: see the ordering note above.
    apply_reaps = bool(getattr(settings, "COMMAND_CENTER_ENGINE_RUN_REAP_APPLY", False))
    limit = engine_run_reaper.DEFAULT_REAP_LIMIT

    # No ``using=``: the reaper resolves ``current_tenant_db_alias()`` itself,
    # which is correct under both flag postures with no branch here. No
    # ``tenant_database_unit``, ``bind_tenant_database`` or ``atomic`` wrapper
    # either -- the reaper establishes and VERIFIES its own tenant scope, and an
    # enclosing unit is exactly what the segmented base exists to avoid.
    report = engine_run_reaper.reap_stale_engine_runs_for_organization(
        organization=organization,
        limit=limit,
        apply=apply_reaps,
    )

    tenant_bind_failures = 0 if report.tenant_bound else 1
    settle_failed_count = len(report.settle_failed)
    summary = {
        "organization_id": report.organization_id,
        "apply": apply_reaps,
        "limit": limit,
        "scanned": report.scanned,
        "reaped": report.reaped,
        "steps_terminalized": report.steps_terminalized,
        "held_back_count": len(report.held_back),
        "tenant_bind_failures": tenant_bind_failures,
        "settle_failed_count": settle_failed_count,
        "tenant_bind_error": report.tenant_bind_error,
    }

    if tenant_bind_failures or settle_failed_count:
        logger.warning(
            "engine_run_reap_sweep_degraded org=%s apply=%s scanned=%s reaped=%s "
            "held_back=%s tenant_bind_failures=%s settle_failed_count=%s reason=%s",
            summary["organization_id"],
            apply_reaps,
            summary["scanned"],
            summary["reaped"],
            summary["held_back_count"],
            tenant_bind_failures,
            settle_failed_count,
            report.tenant_bind_error or "settle_failures",
        )
    else:
        logger.info(
            "engine_run_reap_sweep org=%s apply=%s scanned=%s reaped=%s held_back=%s",
            summary["organization_id"],
            apply_reaps,
            summary["scanned"],
            summary["reaped"],
            summary["held_back_count"],
        )
    return summary


@shared_task(name="command_center.tasks.materialize_alert_deliveries", max_retries=0)
def materialize_alert_deliveries_task(alert_event_id: str, *, organization_id: str) -> dict:
    """Materialize alert delivery readiness rows without sending transports."""
    # THIS TASK NOW BINDS, AND THE COMMENT THAT STOOD HERE SAID THE OPPOSITE.
    # It ruled the task unbound and prescribed exactly the repair now taken: a
    # REQUIRED keyword-only organization_id, with ONE unit opened from that
    # argument enclosing BOTH the .get() below AND the materialize call it
    # feeds. That ruling was stale the moment the unit landed, which is why it
    # is reworded rather than left standing -- a comment contradicting the code
    # below it is the false-record class this campaign deletes rows over. WHAT
    # CHANGED IS WHERE THE IDENTITY COMES FROM, NOT WHETHER THE BOOTSTRAP IS
    # COVERED: the unit DOES enclose the bootstrap read, and the identity now
    # arrives from the ARGUMENT rather than from the row, which is what removes
    # the bootstrap deadlock. THE EXTENT IS THE POINT: the census is a set
    # intersection over reachable names and cannot tell a unit that covers only
    # the resolve from one that covers the resolve AND the work. NO PRODUCER
    # STILL HOLDS and is carried in the census tombstone, so there is no
    # producer to update; any future producer must pass organization_id. Do NOT
    # reach for tenant_database_unit_if_unbound: its leg is decided by the
    # CONNECTION's own live bind record, so a matching live bind passes through
    # and binds NOTHING while no live bind opens one short unit -- the
    # passthrough leg still exists and still binds nothing. The reason to avoid
    # it is EXTENT, not bind: which leg it takes is invisible here and this task
    # must OWN its one unit.
    with tenant_database_unit(str(organization_id), using=current_tenant_db_alias()):
        alert = AlertEvent.objects.select_related("organization", "run").get(id=alert_event_id)
        return materialize_alert_deliveries(alert=alert)


@shared_task(name="command_center.tasks.dispatch_alert_deliveries", max_retries=0)
def dispatch_alert_deliveries_task(
    *,
    organization_id: str | None = None,
    alert_event_id: str | None = None,
    limit: int = 50,
) -> dict:
    """Dispatch queued alert deliveries without live external transport calls."""
    organization = None
    alert = None
    if organization_id:
        # THE ORG LEG WAS A RESIDUAL UNBOUND LEG AND IS NOW REPAIRED: the unit
        # below ENCLOSES its read and the dispatch. THIS COMMENT USED TO SAY THE
        # OPPOSITE AND WAS STALE THE MOMENT THE UNIT LANDED, which is why it is
        # reworded rather than left standing -- a comment contradicting the code
        # twenty lines below it is the false-record class this campaign deletes
        # rows over. (The pre-repair wording recorded that the leg read
        # AlertDelivery for its organization without a unit and so read zero rows
        # silently under the non-owner role, deferred because the task had no
        # producer. Opening the unit was always the named repair; it has now been
        # taken.) NO PRODUCER STILL HOLDS and is carried in the census tombstone.
        organization = get_command_center_organization_by_id(organization_id)
    if alert_event_id:
        # THE ALERT LEG'S BOOTSTRAP READ IS KNOWINGLY LEFT UNBOUND, AND IT IS THE
        # SAME RESIDUAL CLASS R-13 AND R-14 CARRY. This read is ITSELF filtered
        # under cc_app and ITS ONLY IDENTITY IS THE ROW IT MUST FIRST READ, so no
        # unit can be opened before it. The identity is taken from the row AFTER
        # the read, via select_related, and the unit below encloses the dispatch.
        # DO NOT INVENT AN ARGUMENT FOR THIS LEG HERE; that is R-13's and R-14's
        # signature change, and it is tracked as its own residual.
        alert = AlertEvent.objects.select_related("organization", "run").get(id=alert_event_id)
        organization = getattr(alert, "organization", None)
    bound_identity = getattr(organization, "id", None) or organization_id
    if bound_identity is None:
        return dispatch_alert_deliveries(organization=organization, alert=alert, limit=limit)
    # ONE UNIT, ENTERED WITH ``with``, ENCLOSING THE DISPATCH. A BARE CALL TO A
    # CONTEXT MANAGER BINDS NOTHING -- this module's own census note says so, and
    # the census credits a ``with`` the body ENTERS. The unit is opened from the
    # IDENTITY, never from a row read inside it, so it is not the R-13/R-14
    # bootstrap deadlock.
    #
    with tenant_database_unit(str(bound_identity), using=current_tenant_db_alias()):
        return dispatch_alert_deliveries(organization=organization, alert=alert, limit=limit)


@shared_task(name="command_center.tasks.dispatch_queued_alert_deliveries", max_retries=0)
def dispatch_queued_alert_deliveries_task(*, limit: int = 100) -> dict:
    # Calls the plain fan-out function directly. It is deliberately NOT a task of
    # its own: a new task name would need a route entry in the Celery app's
    # task_routes configuration, outside this slice.
    # This task keeps its existing name and route.
    return dispatch_queued_alert_deliveries(limit=limit)
