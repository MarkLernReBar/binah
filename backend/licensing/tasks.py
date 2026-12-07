"""Celery entrypoint for usage reconciliation."""

from celery import shared_task

from licensing.reconciliation import run_usage_reconciliation


@shared_task(name="licensing.reconcile_usage_reservations")
def reconcile_usage_reservations_task() -> dict[str, object]:
    return run_usage_reconciliation()
