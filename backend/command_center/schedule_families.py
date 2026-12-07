"""The TaskOutbox schedule family this app owns.

``stale_engine_run_reap`` terminalizes ``EngineRun`` rows abandoned by a worker
that died without running any Python ``finally`` -- a SIGKILL, an OOM kill, a
container eviction, a deploy mid-send. Everything a ``finally`` can reach is
already handled by the owning worker; this family exists for what it structurally
cannot, and it is the reason an abandoned run cannot throttle an organization
forever.

The source tree registered a second family here that read a tenant's CRM sender
roster. That surface does not exist in this product, and a family whose
``candidate_rows`` reads a table nobody has is not "inert": it is a row admitted
every fifteen minutes per tenant that then fails forever. So it is absent.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any, Iterable

from django.utils import timezone

from task_outbox.contracts import Principal, SystemPrincipal, WorkLane
from task_outbox.periodic_cadence import PeriodicCadence
from task_outbox.schedule_registry import (
    ScheduleFamily,
    family_admitted_for_current_profile,
    register_schedule_family,
)

STALE_ENGINE_RUN_REAP_FAMILY_KEY = "command_center.stale_engine_run_reap"
STALE_ENGINE_RUN_REAP_TASK_NAME = (
    "command_center.tasks.reap_stale_engine_runs_for_organization"
)
#: Hourly. Sub-hourly is churn against a reap threshold that floors at 12 hours
#: (``MINIMUM_REAP_AFTER_SECONDS``), and hourly times the per-tick row bound
#: (``DEFAULT_REAP_LIMIT``, 200) is ~4,800 rows per organization per day -- more
#: than an order above the measured accrual, so an existing backlog drains
#: without a separate operator action.
STALE_ENGINE_RUN_REAP_CADENCE = PeriodicCadence.fixed_bucket(3600)


def _stale_engine_run_reap_candidate_rows(organization: Any, using: str) -> Iterable[datetime]:
    """Yield ONE sentinel per organization, UNCONDITIONALLY.

    Deliberately NOT gated on activity, and this is the one place a reader is
    most likely to "fix" it into the neighbouring family's shape.
    ``_candidate_rows`` above gates on ``has_active_enrollment_work`` so a quiet
    organization yields nothing. A QUIET ORGANIZATION IS EXACTLY WHERE ABANDONED
    RUNS SIT: the incident that motivated this family was thousands of RUNNING
    rows left behind by a handful of enrollments that had long since finished.
    An activity predicate here would gate the reaper off precisely for the tenant
    that most needs it -- permanently, and with no signal that it had.

    The cost of being unconditional is 24 admitted rows per organization per day,
    a quarter of what the 15-minute sender-departure bucket would cost if IT were
    unconditional. That asymmetry is why that family gates and this one does not.

    The learning-profile check is a DIFFERENT axis and stays: it is cell-wide
    rather than per-organization, so yielding nothing there creates no per-tenant
    blind spot. It carries no ``override_setting_name`` on purpose -- see the
    block comment above :data:`STALE_ENGINE_RUN_REAP_SCHEDULE_FAMILY`.
    """

    if not family_admitted_for_current_profile(learning_cell_eligible=False):
        return
    yield timezone.now()


def _stale_engine_run_reap_is_due(candidate: datetime) -> bool:
    return STALE_ENGINE_RUN_REAP_CADENCE.is_due(candidate)


def _build_stale_engine_run_reap_payload(organization: Any, candidate: datetime) -> dict:
    """Organization only. The apply authorization is NEVER carried in here.

    This payload is built on the dispatcher inside the fan-out transaction and is
    then DURABLE in the TaskOutbox row, replayed VERBATIM on every redelivery,
    retry and sweeper re-arm (``retry()`` explicitly refuses to replace it). An
    ``apply=True`` embedded here would be a FROZEN AUTHORIZATION: flipping the
    operator switch off would not disarm rows already queued, which is the
    opposite of what a kill switch is for. The leaf reads the flag at execution
    time instead, so an already-queued row disarms at its next delivery.
    """

    return {"args": [], "kwargs": {"organization_id": str(organization.pk)}}


def _build_stale_engine_run_reap_request_hash(organization: Any, candidate: datetime) -> str:
    period_key = STALE_ENGINE_RUN_REAP_CADENCE.period_key(candidate)
    return hashlib.sha256(
        f"{STALE_ENGINE_RUN_REAP_TASK_NAME}:{organization.pk}:{period_key}".encode("utf-8")
    ).hexdigest()


def _build_stale_engine_run_reap_principal(organization: Any, candidate: datetime) -> Principal:
    return SystemPrincipal(
        name="stale-engine-run-reap-beat",
        grant="command_center.stale_engine_run_reap.schedule",
    )


# THE THREE DIFFERENCES FROM THE FAMILY ABOVE, each with its reason.
#
# 1. LANE IS BEAT_FANOUT, NOT CRM_IO. The neighbour is CRM_IO for exactly one
#    reason -- it reads a CRM sender roster. This family touches no provider and
#    is pure tenant-local SQL, which is what BEAT_FANOUT names. The leaf's Celery
#    route follows the LANE, not the app label.
#
# 2. candidate_rows IS UNCONDITIONAL. See its docstring; an activity predicate
#    here would rebuild the very defect this family exists to clear.
#
# 3. THERE IS NO REGISTRY-LEVEL KILL SWITCH, and adding one would be a
#    regression rather than a hardening. ``family_admitted_for_current_profile``
#    is consumed INSIDE candidate_rows, so when it returns False NO TaskOutbox
#    ROW IS WRITTEN and there is no evidence of anything. This family is
#    deliberately not registered in WS_C_REQUIRED_SWEEPS and does not call
#    ``record_scheduled_sweep_completion``, so the per-organization,
#    per-period TaskOutbox row is its ONLY liveness evidence -- and a
#    registry-level switch destroys it, collapsing "disarmed", "misconfigured"
#    and "registration silently lost" into one indistinguishable state. That
#    last one is not hypothetical: the family registry is a bare in-process
#    dict with no persistence and no migration, so a missed ``AppConfig.ready``
#    import produces exactly the same nothing. Silent accumulation with no
#    signal is precisely how the incident backlog went unnoticed.
#
#    The operator lever is instead the leaf-read
#    ``COMMAND_CENTER_ENGINE_RUN_REAP_APPLY`` flag, where the row IS still
#    admitted, delivered, reports its zeros and completes. The
#    ``*_SCHEDULE_FAMILY_ENABLED`` settings are the NAMING precedent for that
#    flag and explicitly NOT the consumption precedent: do not wire it through
#    ``override_setting_name`` later on the strength of the name alone.
#
# A DISARMED HOUR IS CONSUMED, NOT DEFERRED. While the flag is off the row is
# still admitted and still completes DONE, so that organization-and-period
# request hash is spent. Re-arming mid-hour does not retroactively reap that
# hour -- the next bucket does. Bounded at one hour, and written down here so an
# operator who flips the switch is not waiting for a reap that will not come.
STALE_ENGINE_RUN_REAP_SCHEDULE_FAMILY = ScheduleFamily(
    family_key=STALE_ENGINE_RUN_REAP_FAMILY_KEY,
    task_name=STALE_ENGINE_RUN_REAP_TASK_NAME,
    lane=WorkLane.BEAT_FANOUT,
    candidate_rows=_stale_engine_run_reap_candidate_rows,
    is_due=_stale_engine_run_reap_is_due,
    build_payload=_build_stale_engine_run_reap_payload,
    build_request_hash=_build_stale_engine_run_reap_request_hash,
    build_principal=_build_stale_engine_run_reap_principal,
)


def register_command_center_schedule_families() -> None:
    register_schedule_family(STALE_ENGINE_RUN_REAP_SCHEDULE_FAMILY)
