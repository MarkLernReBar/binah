"""The one "publish it now" path for task-outbox producers.

A producer that admits a row and wants it worked at once -- rather than on the
drain's next tick -- releases the row and publishes a slim ticket. The worker
claims that row on the alias the task resolves, and every producer used to copy
the same release-then-publish block, each free to get the alias wrong. This
module is that block, once: it resolves the target, REFUSES before releasing
anything when the row sits on an alias the worker cannot claim on, then releases
and publishes.

The refusal is the whole point. A producer that released a row onto an alias the
worker does not claim leaves the work invisible until the sweeper returns the
lease, and for the interactive lane -- which nothing drains -- it is never
retried at all. A refusal releases nothing: a durable-lane row stays ``pending``
and the drain owns it, and an interactive producer must refuse its request
instead.

Binah has ONE database, so the target is the task's configured alias and the
mismatch check is what stays: a producer that computed its alias from somewhere
else than the worker will find out here, before the release, rather than by
watching work disappear.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from task_outbox import drain
from task_outbox.contracts import SlimTicket, WorkLane
from task_outbox.envelope import (
    OUTBOX_REF_TASK_HEADER,
    TASK_NAME_HEADER,
    publish_ticket,
)
from task_outbox.lane_capacity import lane_capacity_for
from tenancy.context import ORGANIZATION_ID_TASK_HEADER

logger = logging.getLogger(__name__)


class ImmediatePublishRefused(RuntimeError):
    """The row's alias is not one its worker could claim on; nothing was released."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class PublishTarget:
    """Where a released row lives, so a ticket can be claimed there."""

    using: str


def resolve_publish_target(task: Any, organization_id: Any, *, using: str) -> PublishTarget:
    """The alias to release on, or raise.

    ``using`` is the alias the producer wrote the row on (its
    ``current_tenant_db_alias()``). Raises :class:`ImmediatePublishRefused` when
    a delivery published for that row could not claim it.
    """

    if not isinstance(using, str) or not using.strip():
        raise ValueError("using must name the alias the outbox row was written on")
    # The worker claims a delivery on the alias the task itself resolves, so the
    # row must have been written there.
    worker_alias = task.database_alias_resolver(_uuid(organization_id))
    if using != worker_alias:
        raise ImmediatePublishRefused("row_alias_unclaimable")
    return PublishTarget(using=using)


def ticket_headers(ticket: SlimTicket, target: PublishTarget) -> dict[str, str]:
    """The routing headers a delivery of ``ticket`` needs, reference included.

    For a producer that must run a released ticket in-process (``Task.apply``)
    instead of through :func:`publish_ticket`; the worker resolves its alias
    from these exactly as it does from a broker message.
    """

    headers = {
        TASK_NAME_HEADER: ticket.task_name,
        ORGANIZATION_ID_TASK_HEADER: str(ticket.org_id),
        OUTBOX_REF_TASK_HEADER: str(ticket.outbox_ref),
    }
    return headers


def publish_due_now(task: Any, organization: Any, *, using: str) -> int:
    """Release and publish this organization's due rows for ``task``; never raises.

    The task's registered name and lane decide what is released: only rows of
    this task, on its lane, with the drain's capacity, batch limit and release
    lease, so this path and the drain cannot disagree. The scheduled drain is
    the backstop for anything this does not publish. Returns the number
    published.
    """

    # Imported here: task_outbox.tasks imports this package's publisher, which
    # imports task_outbox.tasks at module scope.
    from task_outbox.tasks import (
        DEFAULT_RELEASE_LEASE_SECONDS,
        DRAIN_LIMIT_PER_ORG_LANE,
        RELEASE_LEASE_SECONDS,
    )

    organization_id = getattr(organization, "pk", None)
    task_name = getattr(task, "name", None)
    raw_lane = getattr(task, "lane", None)
    # Checked on the raw attribute, before any WorkLane() conversion, so each
    # refusal names its own reason instead of collapsing into a generic failure.
    if raw_lane is None:
        logger.error(
            "task-outbox immediate publish refused for %s (organization %s): the task has "
            "no lane, so nothing can be released for it",
            task_name,
            organization_id,
        )
        return 0
    if raw_lane == WorkLane.INTERACTIVE:
        logger.error(
            "task-outbox immediate publish refused for %s (organization %s): interactive "
            "work is released one row at a time, not drained",
            task_name,
            organization_id,
        )
        return 0
    published = 0
    try:
        lane = WorkLane(raw_lane)
        target = resolve_publish_target(task, organization_id, using=using)
        tickets = drain.release_due(
            organization=organization,
            lane=lane,
            capacity_k=lane_capacity_for(organization, lane),
            limit=DRAIN_LIMIT_PER_ORG_LANE,
            using=target.using,
            allowed_task_names=frozenset({task_name}),
            release_lease_seconds=RELEASE_LEASE_SECONDS.get(lane, DEFAULT_RELEASE_LEASE_SECONDS),
        )
        for ticket in tickets:
            publish_ticket(task, ticket)
            published += 1
    except ImmediatePublishRefused as refusal:
        # ERROR: a refusal means this organization's rows are on an alias the
        # immediate path cannot address, which is a configuration fault, not
        # load. Nothing was released, so the drain still owns every row.
        logger.error(
            "task-outbox immediate publish refused for %s (organization %s, alias %s): %s; "
            "nothing was released, the scheduled drain will publish it",
            task_name,
            organization_id,
            using,
            refusal.reason,
        )
    except Exception:  # noqa: BLE001 - the scheduled drain publishes what this did not
        logger.warning(
            "task-outbox immediate publish failed for %s (organization %s, %d published); "
            "the scheduled drain will publish the rest",
            task_name,
            organization_id,
            published,
            exc_info=True,
        )
    return published


def _uuid(value: Any) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))
