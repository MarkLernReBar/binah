"""Celery tasks for Organization Knowledge maintenance."""

from __future__ import annotations

from datetime import datetime, timezone as dt_timezone
from typing import Any

from celery import shared_task

from task_outbox.celery import TaskOutboxTask
from task_outbox.contracts import WorkLane

from .graph_snapshot import build_snapshot
from .maintenance import cleanup_expired
from .schedule_families import GRAPH_SNAPSHOT_TASK_NAME, REFLECTION_TASK_NAME, RETENTION_CLEANUP_LIMIT
from .services import KnowledgeRequestContext, KnowledgeServiceError, WRITE_PERMISSION


def _parse_scheduled_as_of(value: str) -> datetime:
    if not isinstance(value, str):
        raise KnowledgeServiceError("scheduled retention as_of must be an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise KnowledgeServiceError("scheduled retention as_of must be an ISO timestamp") from exc
    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        raise KnowledgeServiceError("scheduled retention as_of must include a timezone")
    normalized = parsed.astimezone(dt_timezone.utc)
    boundary = normalized.replace(hour=0, minute=0, second=0, microsecond=0)
    if normalized != boundary:
        raise KnowledgeServiceError("scheduled retention as_of must be the UTC day boundary")
    return boundary


@shared_task(
    name="organization_knowledge.run_retention_cleanup_for_organization",
    bind=True,
    max_retries=1,
    base=TaskOutboxTask,
    lane=WorkLane.BEAT_FANOUT,
)
def run_retention_cleanup_for_organization(
    self,
    organization_id: str,
    as_of: str,
) -> dict[str, Any]:
    """Tombstone one fixed daily retention batch for one bound organization."""

    parsed_as_of = _parse_scheduled_as_of(as_of)
    day_key = parsed_as_of.date().isoformat()
    context = KnowledgeRequestContext.from_system_principal(
        organization=organization_id,
        actor_id="system:organization-knowledge-retention",
        permission_scope=(WRITE_PERMISSION,),
        purpose="Apply the organization knowledge retention policy.",
        request_id=f"organization-knowledge-retention:{organization_id}:{day_key}",
        system_actor_reason="TaskOutbox delivered the registered daily retention family.",
    )
    # PONYTAIL: 1,000 objects per organization per UTC day is the current
    # ceiling. The durable receipt's has_more flag is the upgrade seam for a
    # future bounded continuation; this task must not create a second scheduler.
    return cleanup_expired(
        context,
        as_of=parsed_as_of,
        limit=RETENTION_CLEANUP_LIMIT,
    )


@shared_task(
    name=GRAPH_SNAPSHOT_TASK_NAME,
    bind=True,
    max_retries=1,
    base=TaskOutboxTask,
    lane=WorkLane.BEAT_FANOUT,
)
def run_graph_snapshot_for_organization(
    self,
    organization_id: str,
    as_of: str,
) -> dict[str, Any]:
    """Materialize one fixed daily accepted-knowledge graph snapshot for one org."""

    parsed_as_of = _parse_scheduled_as_of(as_of)
    day_key = parsed_as_of.date().isoformat()
    context = KnowledgeRequestContext.from_system_principal(
        organization=organization_id,
        actor_id="system:organization-knowledge-graph-snapshot",
        permission_scope=(WRITE_PERMISSION,),
        purpose="Materialize the organization knowledge graph snapshot.",
        request_id=f"organization-knowledge-graph-snapshot:{organization_id}:{day_key}",
        system_actor_reason="TaskOutbox delivered the registered daily graph snapshot family.",
    )
    return build_snapshot(context, as_of=parsed_as_of)


@shared_task(name=REFLECTION_TASK_NAME, bind=True, base=TaskOutboxTask,
             lane=WorkLane.BEAT_FANOUT, max_retries=2)
def run_knowledge_reflection(self, organization_id: str, as_of: str) -> dict[str, Any]:
    from tenancy.context import get_current_organization_id
    from users.models import Organization
    from .reflection_runner import run_reflection

    if str(get_current_organization_id()) != str(organization_id):
        raise KnowledgeServiceError("reflection task organization mismatch")
    organization = Organization.objects.get(pk=organization_id)
    return run_reflection(organization, as_of=_parse_scheduled_as_of(as_of))


__all__ = [
    "run_knowledge_reflection",
    "run_graph_snapshot_for_organization",
    "run_retention_cleanup_for_organization",
]
