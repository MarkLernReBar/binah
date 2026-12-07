"""GLOBAL-scoped ops work: admission store outside any tenant DB or the control plane.

D25 A9 (S1) — a ``GLOBAL``-scoped :class:`task_outbox.contracts.ReadyEnvelope`
is its own admission scope, never checked against the tenant roster. Admitted
GLOBAL work is claimed against this dedicated store
(:class:`task_outbox.models.GlobalOpsWork`), never ``TaskOutbox``, never a
tenant DB, never the control-plane DB, and bounded by its own small, fixed
concurrency limit (:data:`GLOBAL_WORK_CONCURRENCY_LIMIT`) — K is a
per-(tenant, lane) concept and does not apply here.

**Precondition — this module ships inert by construction.** Today
``task_outbox/celery.py``'s ``claim_work``/``TaskOutboxTask`` have no
``GlobalOpsWork``-aware branch at all: a ticket carrying
``GLOBAL_WORK_ORGANIZATION_ID`` would publish successfully and then find no
matching ``TaskOutbox`` row at claim time, a silent no-op worse than an
outright reject. :func:`release_due_global` is therefore load-bearing-safe
only because ``settings.SYSTEM_PRINCIPAL_ALLOWLIST`` defaults to an empty
list — no row's ``principal.name`` can ever pass the release-time check, so
nothing is released/published, regardless of how many rows are enqueued.
Populating the allowlist before a worker-side GlobalOpsWork claim branch
exists would silently break GLOBAL work end-to-end; that claim branch is a
future slice's scope, not this one's.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from django.conf import settings
from django.db import connections, transaction
from django.utils import timezone

from asgiref.sync import async_to_sync

from task_outbox.contracts import (
    GLOBAL_WORK_ORGANIZATION_ID,
    SlimTicket,
    SystemPrincipal,
    WorkLane,
    WorkStatus,
    principal_from_payload,
    principal_payload,
    validate_task_name,
)
from task_outbox.models import GlobalOpsWork
from task_outbox.observability import (
    AsyncMetricSink,
    LoggingMetricSink,
    emit_global_ops_metrics,
)

DATABASE_ALIAS = "default"

#: A small, fixed bound for ALL GlobalOpsWork regardless of lane — deliberately
#: NOT task_outbox.tasks.LANE_CAPACITY, which is a per-(tenant, lane) concept
#: that does not apply to this global, org-less store.
GLOBAL_WORK_CONCURRENCY_LIMIT = 10

#: Flip to True in the same change that teaches ``task_outbox/celery.py``'s
#: ``claim_work``/``TaskOutboxTask`` to claim :class:`GlobalOpsWork` rows (and
#: teaches ``sweep.py`` to recover them). Until then :func:`release_due_global`
#: refuses to release anything even if an operator populates
#: ``SYSTEM_PRINCIPAL_ALLOWLIST`` -- see the check in that function for why a
#: released-but-unclaimable row is worse than no release at all.
#:
#: Deliberately a module constant, not a setting: it describes whether *code*
#: exists, so it must not be switchable by configuration.
WORKER_CAN_CLAIM_GLOBAL_OPS_WORK = False

logger = logging.getLogger(__name__)


class OutboxGlobalClaimUnsupported(RuntimeError):
    """Raised when GLOBAL release is requested before a claim branch exists."""


def worker_can_claim_global_ops_work() -> bool:
    """Whether any worker-side code can claim a released GlobalOpsWork row.

    Indirected through a function so tests can patch it, and so the eventual
    real implementation can replace the constant with an actual capability
    probe without changing call sites.
    """

    return WORKER_CAN_CLAIM_GLOBAL_OPS_WORK


def _emit_not_allowlisted_metric_best_effort(
    *,
    sink: AsyncMetricSink,
    lane: WorkLane,
    not_allowlisted: int,
) -> None:
    if not_allowlisted <= 0:
        return
    try:
        async_to_sync(emit_global_ops_metrics)(
            sink=sink,
            cell=str(getattr(settings, "CELL_ID", "") or "default"),
            organization=GLOBAL_WORK_ORGANIZATION_ID,
            lane=lane.value,
            not_allowlisted=not_allowlisted,
            observed_at=timezone.now(),
        )
    except Exception:
        logger.warning("global_ops not-allowlisted metric emission failed", exc_info=True)


def enqueue_global_work(
    principal: SystemPrincipal,
    task_name: str,
    lane: WorkLane | str,
    payload: dict,
    available_at: datetime | None = None,
) -> GlobalOpsWork:
    """Create one due GlobalOpsWork row.

    Needed for tests (and any future producer) even though nothing calls it in
    production yet — no worker-side code can claim a GlobalOpsWork row until a
    future slice builds that claim branch (see module docstring).
    """

    if not isinstance(principal, SystemPrincipal):
        raise TypeError("enqueue_global_work requires a SystemPrincipal")
    normalized_task_name = validate_task_name(task_name)
    try:
        normalized_lane = WorkLane(lane)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"unsupported work lane: {lane!r}") from exc
    if not isinstance(payload, dict):
        raise TypeError("payload must be a JSON object")
    normalized_available_at = available_at or timezone.now()
    if timezone.is_naive(normalized_available_at):
        raise ValueError("available_at must be a timezone-aware datetime")

    return GlobalOpsWork.objects.using(DATABASE_ALIAS).create(
        principal=principal_payload(principal),
        task_name=normalized_task_name,
        lane=normalized_lane,
        payload=payload,
        available_at=normalized_available_at,
    )


def _positive_integer(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field} must be a positive integer")
    return value


def release_due_global(
    *,
    lane: WorkLane | str,
    capacity: int,
    limit: int,
    release_lease_seconds: int = 60,
    metric_sink: AsyncMetricSink | None = None,
) -> list[SlimTicket]:
    """Release due GlobalOpsWork rows for one lane, bounded by ``capacity``/``limit``.

    Mirrors :func:`task_outbox.drain.release_due`'s atomic-release structure
    (advisory xact lock + row-level ``FOR UPDATE SKIP LOCKED``) but bounded by
    a single fixed ``capacity`` rather than a per-org K, since GlobalOpsWork
    carries no organization axis.

    **Critical safety behavior:** for each due candidate, ``principal.name``
    (decoded via :func:`task_outbox.contracts.principal_from_payload`) is
    re-validated against ``settings.SYSTEM_PRINCIPAL_ALLOWLIST`` at release
    time — a row whose principal is not currently allowlisted is left
    ``pending`` (never released, never silently dropped), observable via a log
    line and a metric counter, and stays eligible for a later call once the
    allowlist is updated. Only allowlisted rows are flipped to ``released``
    and returned as tickets addressed to
    :data:`task_outbox.contracts.GLOBAL_WORK_ORGANIZATION_ID`.
    """

    try:
        normalized_lane = WorkLane(lane)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"unsupported work lane: {lane!r}") from exc
    if normalized_lane == WorkLane.INTERACTIVE:
        raise ValueError("interactive lane is not released by durable drainers")
    capacity = _positive_integer(capacity, field="capacity")
    limit = _positive_integer(limit, field="limit")
    release_lease_seconds = _positive_integer(release_lease_seconds, field="release_lease_seconds")
    sink = metric_sink or LoggingMetricSink()

    connection = connections[DATABASE_ALIAS]
    if connection.vendor != "postgresql":
        raise RuntimeError("release_due_global requires PostgreSQL")

    allowlist = frozenset(
        str(name).strip()
        for name in (getattr(settings, "SYSTEM_PRINCIPAL_ALLOWLIST", None) or ())
        if str(name).strip()
    )
    if allowlist and not worker_can_claim_global_ops_work():
        # A6.9/A10-S1 fail-fast. Everything below is correct in isolation, but
        # releasing a GlobalOpsWork row is only safe once a worker can CLAIM
        # one. Today claim_work/TaskOutboxTask query TaskOutbox exclusively, so
        # a released GLOBAL ticket publishes fine and then finds no matching
        # row: no execution, no log, no metric, no DLQ -- and sweep.py never
        # looks at GlobalOpsWork either, so the row is not even reclaimed. That
        # is strictly worse than not releasing at all.
        #
        # The empty-allowlist default was the only thing preventing this, which
        # made a single settings change enough to break GLOBAL work silently.
        # Refuse loudly instead of relying on a default staying untouched.
        raise OutboxGlobalClaimUnsupported(
            "SYSTEM_PRINCIPAL_ALLOWLIST is populated but no worker-side GlobalOpsWork "
            "claim branch exists, so released GLOBAL work would be published and then "
            "silently never claimed or swept. Build the claim branch (and flip "
            "WORKER_CAN_CLAIM_GLOBAL_OPS_WORK) before populating the allowlist."
        )

    with transaction.atomic(using=DATABASE_ALIAS):
        with connection.cursor() as cursor:
            # A dedicated advisory lock name per lane serializes concurrent
            # release_due_global calls for that lane so the in-flight count
            # read below and the candidate release stay consistent — the same
            # reasoning as release_due's per-(org, lane) mutex, minus the org
            # axis this global store does not have.
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                [f"global-ops-release:{normalized_lane.value}"],
            )
        now = timezone.now()
        in_flight = (
            GlobalOpsWork.objects.using(DATABASE_ALIAS)
            .filter(
                lane=normalized_lane,
                status__in=(WorkStatus.RELEASED, WorkStatus.RUNNING),
            )
            .count()
        )
        slots = max(capacity - in_flight, 0)
        take = min(slots, limit)
        if take <= 0:
            return []

        candidates = list(
            GlobalOpsWork.objects.using(DATABASE_ALIAS)
            .select_for_update(skip_locked=True)
            .filter(
                lane=normalized_lane,
                status__in=(WorkStatus.PENDING, WorkStatus.RETRY_PENDING),
                available_at__lte=now,
            )
            .order_by("available_at", "created_at", "id")[:take]
        )
        if not candidates:
            return []

        allowed_ids: list = []
        tickets: list[SlimTicket] = []
        not_allowlisted_count = 0
        for row in candidates:
            principal = None
            try:
                principal = principal_from_payload(row.principal)
            except (TypeError, ValueError):
                principal = None
            if isinstance(principal, SystemPrincipal) and principal.name in allowlist:
                allowed_ids.append(row.id)
                tickets.append(
                    SlimTicket(
                        task_name=row.task_name,
                        org_id=GLOBAL_WORK_ORGANIZATION_ID,
                        outbox_ref=row.id,
                    )
                )
            else:
                not_allowlisted_count += 1
                logger.warning(
                    "global_ops: candidate %s principal is not in "
                    "SYSTEM_PRINCIPAL_ALLOWLIST; leaving pending for re-evaluation",
                    row.id,
                )

        if allowed_ids:
            released_at = timezone.now()
            GlobalOpsWork.objects.using(DATABASE_ALIAS).filter(id__in=allowed_ids).update(
                status=WorkStatus.RELEASED,
                released_at=released_at,
                lease_expires_at=released_at + timedelta(seconds=release_lease_seconds),
                updated_at=released_at,
            )

    _emit_not_allowlisted_metric_best_effort(
        sink=sink, lane=normalized_lane, not_allowlisted=not_allowlisted_count
    )
    return tickets
