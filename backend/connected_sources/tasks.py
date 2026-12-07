"""The recurring pull leaf: one bound organization, bounded pages.

Base class is a correctness requirement, not a preference. ``PullPage`` work makes
HTTP calls, so it must run OUTSIDE an open database transaction: under the plain
``TaskOutboxTask`` base the whole body would sit inside one outer atomic whose GUC
was bound once, and every per-unit bind inside it would be a savepoint of that
same transaction. ``SegmentedTaskOutboxTask`` runs ``run()`` outside any
transaction and commits each unit independently, which is exactly what "propose,
then checkpoint" needs. The name is therefore registered in
``SEGMENTED_MIGRATED_TASK_NAMES`` (``task_outbox/envelope.py``), and the two
halves of that registration are load-bearing in both directions.

``organization_id`` is REQUIRED. The schedule registry fans out one tenant at a
time; a cross-organization pull here would look green while reading one tenant's
sources, so the argument is checked rather than defaulted.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from celery import shared_task

from task_outbox.celery import SegmentedTaskOutboxTask
from task_outbox.contracts import WorkLane
from tenancy.context import get_current_organization_id, organization_scope

from .schedule_families import SCHEDULED_PULL_TASK_NAME
from .services import list_connections
from .sync import (
    MAX_PAGES_PER_SCHEDULED_RUN,
    sync_organization_connections,
)

logger = logging.getLogger(__name__)

SYSTEM_ACTOR_ID = "system:connected-sources"


def _context(organization_id: str):
    from organization_knowledge.services import (
        KnowledgeRequestContext,
        WRITE_PERMISSION,
    )

    return KnowledgeRequestContext.from_system_principal(
        organization=organization_id,
        actor_id=SYSTEM_ACTOR_ID,
        permission_scope=(WRITE_PERMISSION,),
        purpose="Pull connected sources into the Company Brain review queue.",
        request_id=f"connected-sources:{organization_id}:{uuid.uuid4()}",
        system_actor_reason=(
            "TaskOutbox delivered the registered hourly connected-source pull family."
        ),
    )


def _sync_organization(organization_id: str) -> dict[str, Any]:
    context = _context(organization_id)
    # The listing is a bounded read of the tenant's own rows; it is what tells an
    # operator how many enabled sources the run was allowed to consider.
    sources = list_connections(organization_id)
    enabled = [row for row in sources if row.enabled]
    result = sync_organization_connections(
        context, max_pages=MAX_PAGES_PER_SCHEDULED_RUN, max_connections=50
    )
    summary = {
        "organization_id": str(organization_id),
        "enabled_sources": len(enabled),
        "disabled_sources": len(sources) - len(enabled),
        **result,
    }
    if result["failed"]:
        logger.warning(
            "connected source pull degraded org=%s connections=%s failed=%s partial=%s proposed=%s",
            summary["organization_id"],
            result["connections"],
            result["failed"],
            result["partial"],
            result["proposed"],
        )
    else:
        logger.info(
            "connected source pull org=%s connections=%s proposed=%s",
            summary["organization_id"],
            result["connections"],
            result["proposed"],
        )
    return summary


@shared_task(
    name=SCHEDULED_PULL_TASK_NAME,
    base=SegmentedTaskOutboxTask,
    lane=WorkLane.BEAT_FANOUT,
    max_retries=2,
)
def run_scheduled_pull_for_organization(*, organization_id: str) -> dict[str, Any]:
    """Pull one bounded batch from every enabled source of one organization."""

    if not organization_id:
        raise ValueError(
            "run_scheduled_pull_for_organization requires organization_id: the "
            "schedule registry delivers one organization per row and this leaf "
            "must never widen to every tenant"
        )

    ambient = get_current_organization_id()
    if ambient and str(ambient) != str(organization_id):
        # Never re-scope onto another tenant's data because a caller asked.
        raise ValueError(
            "run_scheduled_pull_for_organization was called with an organization "
            "that does not match the ambient tenant scope"
        )
    if not ambient:
        # A direct call (a test, a management command) has no claim-delivered
        # scope; bind it for the body and RESTORE afterwards.
        with organization_scope(organization_id=str(organization_id)):
            return _sync_organization(organization_id)
    return _sync_organization(organization_id)


__all__ = [
    "SCHEDULED_PULL_TASK_NAME",
    "run_scheduled_pull_for_organization",
]
