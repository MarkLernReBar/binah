"""The one Celery task trainer owns.

Ported from ``backend/trainer/tasks.py``. It is a thin broker entry: resolve the
organization, delegate to the service, log the counts. All policy lives in
``trainer.scheduled_recenter``, which is what makes the same behavior reachable
from a shell or a test without a broker.
"""

from __future__ import annotations

import logging
from typing import Any

from celery import shared_task

from task_outbox.celery import TaskOutboxTask
from task_outbox.contracts import WorkLane

logger = logging.getLogger(__name__)


@shared_task(
    name="trainer.run_scheduled_recentering_for_organization",
    bind=True,
    max_retries=1,
    base=TaskOutboxTask,
    lane=WorkLane.BEAT_FANOUT,
)
def run_scheduled_recentering_for_organization(
    self,
    organization_id: str,
    interval_days: int = 30,
) -> dict[str, Any]:
    from trainer.scheduled_recenter import (
        run_scheduled_recentering_for_organization as run_for_org,
    )
    from users.models import Organization

    try:
        organization = Organization.objects.get(id=organization_id)
    except Organization.DoesNotExist:
        # A deleted tenant is a settled outcome, not a failure to retry: the
        # schedule row that produced this delivery is now moot.
        logger.warning("trainer recenter skipped: org %s not found", organization_id)
        return {"success": False, "error": "organization_not_found"}

    result = run_for_org(organization=organization, interval_days=interval_days)
    logger.info(
        "trainer scheduled recenter org=%s created=%s skipped=%s",
        organization_id,
        result.get("created_count"),
        result.get("skipped_count"),
    )
    return {"success": True, "data": result, "error": None}
