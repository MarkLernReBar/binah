"""The ready_queue admission consumer (D25 A8/A9) — the "task-publisher" component.

Sole consumer of ``ready_queue``: a ``@shared_task`` that turns one
:class:`task_outbox.contracts.ReadyEnvelope` into an admission decision. The
envelope's ``organization_id`` is classified by scope *before* being
validated (never a single "in cache or reject" check):

- **TENANT** (a UUID string) — checked against the cached roster via
  :func:`tenancy.tenant_resolver.resolve_organization`, with a bounded
  resolve-on-miss rather than an automatic reject. Reuses
  :func:`task_outbox.drain.release_due` and
  :func:`task_outbox.envelope.publish_registered_ticket` unchanged — only what
  triggers them changes (a ``ready_queue`` envelope instead of
  ``drain_registered_work``'s unconditional per-tenant tick, which keeps
  running in parallel per the D25 A9 rollout plan; ``release_due``'s
  per-(org, lane) advisory lock makes the two triggers mutually safe).
- **GLOBAL** (the literal string ``"GLOBAL"``) — never checked against the
  tenant roster; its own admission scope, delegated to
  :mod:`task_outbox.global_ops`.
- **malformed** — anything that is not the literal ``"GLOBAL"`` and not a
  UUID string is rejected, never raised.

Only a genuine failure to resolve reaches reject/defer; this admission path
never distinguishes "nothing to release" from an error — both are ordinary,
non-exceptional :class:`AdmissionOutcome` values.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from typing import Any, Literal
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.utils import timezone

from asgiref.sync import async_to_sync
from celery import current_app, shared_task

from task_outbox import global_ops
from task_outbox.contracts import GLOBAL_WORK_ORGANIZATION_ID, ReadyEnvelope
from task_outbox.drain import release_due
from task_outbox.envelope import MIGRATED_TASK_NAMES, publish_registered_ticket
from task_outbox.lane_capacity import lane_capacity_for
from task_outbox.observability import (
    AsyncMetricSink,
    LoggingMetricSink,
    emit_admission_metrics,
)
from task_outbox.tasks import (
    DATABASE_ALIAS,
    DEFAULT_RELEASE_LEASE_SECONDS,
    DRAIN_LIMIT_PER_ORG_LANE,
    RELEASE_LEASE_SECONDS,
)
from task_outbox.organization_read import get_organization as get_command_center_organization_by_id

logger = logging.getLogger(__name__)

AdmissionStatus = Literal["admitted", "rejected", "deferred"]


@dataclass(frozen=True, slots=True)
class AdmissionOutcome:
    status: AdmissionStatus
    reason: str
    released: int
    published: int


def _emit_admission_metric_best_effort(
    *,
    sink: AsyncMetricSink,
    organization_id: object,
    lane: object,
    outcome: str,
) -> None:
    try:
        lane_value = lane.value if hasattr(lane, "value") else str(lane)
        async_to_sync(emit_admission_metrics)(
            sink=sink,
            cell=str(getattr(settings, "CELL_ID", "") or "default"),
            organization=UUID(str(organization_id)),
            lane=lane_value,
            outcome=outcome,
            observed_at=timezone.now(),
        )
    except Exception:
        logger.warning("publisher admission metric emission failed", exc_info=True)


def _admit_tenant(
    envelope: ReadyEnvelope,
    *,
    celery_app: Any,
    metric_sink: AsyncMetricSink | None = None,
) -> AdmissionOutcome:
    sink = metric_sink or LoggingMetricSink()
    # THE ROSTER CHECK IS THE LOCAL ORGANIZATION ROW. The source asked a control
    # plane whether this cell owned the tenant and then, separately, whether a
    # local row existed -- two reads that could disagree during provisioning.
    # Binah owns its tenants in its own database, so there is one read and one
    # answer, and "absent" is a rejection rather than a deferral: nothing will
    # create that row on this product's behalf.
    try:
        organization = get_command_center_organization_by_id(str(envelope.organization_id))
    except ObjectDoesNotExist:
        logger.warning(
            "publisher: TENANT envelope organization %s is not a known organization; rejecting",
            envelope.organization_id,
        )
        _emit_admission_metric_best_effort(
            sink=sink,
            organization_id=envelope.organization_id,
            lane=envelope.lane,
            outcome="rejected",
        )
        return AdmissionOutcome(
            status="rejected", reason="unknown_organization", released=0, published=0
        )

    using = DATABASE_ALIAS

    tickets = release_due(
        organization=organization,
        lane=envelope.lane,
        # The org override (or the lane default), resolved by the same function
        # the beat sweeper uses, so both release paths agree.
        capacity_k=lane_capacity_for(organization, envelope.lane),
        limit=DRAIN_LIMIT_PER_ORG_LANE,
        using=using,
        allowed_task_names=MIGRATED_TASK_NAMES,
        release_lease_seconds=RELEASE_LEASE_SECONDS.get(
            envelope.lane, DEFAULT_RELEASE_LEASE_SECONDS
        ),
    )
    published = 0
    for ticket in tickets:
        publish_registered_ticket(ticket, celery_app=celery_app)
        published += 1

    _emit_admission_metric_best_effort(
        sink=sink,
        organization_id=envelope.organization_id,
        lane=envelope.lane,
        outcome="admitted",
    )
    return AdmissionOutcome(
        status="admitted",
        reason="released" if tickets else "nothing_due",
        released=len(tickets),
        published=published,
    )


def _admit_global(
    envelope: ReadyEnvelope,
    *,
    celery_app: Any,
    metric_sink: AsyncMetricSink | None = None,
) -> AdmissionOutcome:
    sink = metric_sink or LoggingMetricSink()
    tickets = global_ops.release_due_global(
        lane=envelope.lane,
        capacity=global_ops.GLOBAL_WORK_CONCURRENCY_LIMIT,
        limit=global_ops.GLOBAL_WORK_CONCURRENCY_LIMIT,
    )
    published = 0
    for ticket in tickets:
        publish_registered_ticket(ticket, celery_app=celery_app)
        published += 1

    # Never an error even when nothing is released -- with the default empty
    # SYSTEM_PRINCIPAL_ALLOWLIST this is the expected, permanent steady state
    # (see task_outbox/global_ops.py's module docstring).
    _emit_admission_metric_best_effort(
        sink=sink,
        organization_id=GLOBAL_WORK_ORGANIZATION_ID,
        lane=envelope.lane,
        outcome="admitted",
    )
    return AdmissionOutcome(
        status="admitted",
        reason="released" if tickets else "no_allowlisted_work",
        released=len(tickets),
        published=published,
    )


def admit_ready_envelope(envelope: ReadyEnvelope, *, celery_app: Any = None) -> AdmissionOutcome:
    """Classify and admit one ready_queue envelope. Never raises for bad input."""

    resolved_celery_app = celery_app if celery_app is not None else current_app

    if envelope.organization_id == "GLOBAL":
        return _admit_global(envelope, celery_app=resolved_celery_app)

    try:
        UUID(envelope.organization_id)
    except (TypeError, ValueError):
        return AdmissionOutcome(
            status="rejected",
            reason="malformed_organization_id",
            released=0,
            published=0,
        )

    return _admit_tenant(envelope, celery_app=resolved_celery_app)


@shared_task(name="task_outbox.consume_ready_envelope")
def consume_ready_envelope(organization_id: object, lane: object) -> dict[str, object]:
    """The sole ready_queue consumer. Always returns an outcome, never raises."""

    try:
        envelope = ReadyEnvelope(organization_id=organization_id, lane=lane)
    except (TypeError, ValueError) as exc:
        logger.warning(
            "consume_ready_envelope: malformed envelope organization_id=%r lane=%r: %s",
            organization_id,
            lane,
            exc,
        )
        return asdict(
            AdmissionOutcome(
                status="rejected",
                reason="malformed_envelope",
                released=0,
                published=0,
            )
        )

    outcome = admit_ready_envelope(envelope, celery_app=current_app)
    return asdict(outcome)
