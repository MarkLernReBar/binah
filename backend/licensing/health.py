"""Read-only rollout health for usage reconciliation.

Three questions an operator asks about this sweep, answered from durable rows
rather than from the process that happens to be running:

IS IT RUNNING? The durable checkpoint row is the answer, not the beat config: a
scheduled entry that has never completed leaves ``checkpoint`` missing, and a
stale heartbeat means the sweep stopped even though the schedule says otherwise.

DID IT FAIL? A ``FAILED`` checkpoint carries the aliases it reached and the
error type it stopped on.

IS ANYTHING STUCK? ``reservations.expired_pre_execution`` counts the reservations
that should already have been reclaimed, so a non-zero value beside a healthy
schedule means the sweep is not reaching them.

``schedule.registered`` reads the ACTUAL beat schedule on the running Celery app
(``task_outbox.beat_registry``'s declaration), not a database row -- this product
has no database scheduler, and reporting one would be reporting a table that does
not exist.
"""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from licensing.beat_registration import (
    USAGE_RECONCILIATION_INTERVAL_MINUTES,
    USAGE_RECONCILIATION_SCHEDULE_NAME,
    usage_reconciliation_beat_enabled,
)
from licensing.models import UsageEvent, UsageReconciliationCheckpoint
from licensing.reconciliation import CHECKPOINT_KEY


def _expired_reservation_counts(*, now) -> tuple[int, int]:
    reclaimable = 0
    ambiguous = 0
    for metadata in (
        UsageEvent.objects.filter(outcome=UsageEvent.Outcome.RESERVED)
        .values_list("metadata", flat=True)
        .iterator(chunk_size=500)
    ):
        payload = dict(metadata or {})
        if payload.get("reconciliation_required"):
            ambiguous += 1
        expires_raw = str(payload.get("reservation_expires_at") or "")
        try:
            expires_at = timezone.datetime.fromisoformat(expires_raw)
        except ValueError:
            continue
        if expires_at <= now and not payload.get("execution_started"):
            reclaimable += 1
    return reclaimable, ambiguous


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _schedule_installed() -> bool:
    from celery import current_app

    return USAGE_RECONCILIATION_SCHEDULE_NAME in dict(current_app.conf.beat_schedule or {})


def usage_reconciliation_health() -> dict[str, object]:
    now = timezone.now()
    checkpoint = UsageReconciliationCheckpoint.objects.filter(key=CHECKPOINT_KEY).first()
    schedule_installed = _schedule_installed()
    schedule_enabled = schedule_installed and usage_reconciliation_beat_enabled()
    reclaimable, ambiguous = _expired_reservation_counts(now=now)

    lease_expired = bool(
        checkpoint
        and checkpoint.lease_token
        and checkpoint.lease_expires_at
        and checkpoint.lease_expires_at <= now
    )
    heartbeat_stale = bool(
        schedule_enabled
        and (
            checkpoint is None
            or checkpoint.heartbeat_at is None
            or checkpoint.heartbeat_at
            < now - timedelta(minutes=USAGE_RECONCILIATION_INTERVAL_MINUTES * 3)
        )
    )
    checkpoint_failed = bool(
        checkpoint and checkpoint.status == UsageReconciliationCheckpoint.Status.FAILED
    )
    healthy = bool(
        checkpoint
        and schedule_enabled
        and not lease_expired
        and not heartbeat_stale
        and not checkpoint_failed
        and reclaimable == 0
        and ambiguous == 0
    )
    return {
        "healthy": healthy,
        "checkpoint": {
            "exists": checkpoint is not None,
            "status": checkpoint.status if checkpoint else "missing",
            "heartbeat_at": _iso(checkpoint.heartbeat_at) if checkpoint else None,
            "last_completed_at": _iso(checkpoint.last_completed_at) if checkpoint else None,
            "lease_expired": lease_expired,
            "heartbeat_stale": heartbeat_stale,
            "last_result": dict(checkpoint.last_result or {}) if checkpoint else {},
        },
        "reservations": {
            "expired_pre_execution": reclaimable,
            "ambiguous_started": ambiguous,
        },
        "schedule": {
            "registered": schedule_installed,
            "enabled": schedule_enabled,
            "name": USAGE_RECONCILIATION_SCHEDULE_NAME,
        },
    }
