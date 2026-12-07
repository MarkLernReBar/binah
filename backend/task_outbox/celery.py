"""Celery base task backed by tenant-local durable TaskOutbox rows."""

from __future__ import annotations

import contextvars
import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterator, NoReturn, Optional
from uuid import UUID

from celery import Task
from task_outbox.env_config import env as config

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.utils import timezone

from task_outbox.authority import (
    AuthorityEffectAlreadySatisfied,
    AuthorityEffectOutcome,
    AuthorityValidationDenied,
    DeniedAuthorityWork,
    InvalidAuthorityBinding,
    PoisonedAuthorityWork,
    PoisonedTaskWork,
    finalize_post_effect_authority,
    notify_denied_authority_work,
    notify_poisoned_authority_work,
    notify_poisoned_task_work,
    require_post_effect_authority_finalizer,
    validate_pre_effect_authority,
)
from task_outbox.claim import claim_work
from task_outbox.contracts import (
    ClaimedWork,
    PreEffectAuthorityContextContract,
    WorkLane,
    WorkStatus,
)
from task_outbox.envelope import (
    InvalidOutboxEnvelope,
    is_migrated_task,
    is_segmented_migrated_task,
    parse_migrated_envelope,
)
from task_outbox.models import TaskOutbox, TaskOutboxDeadLetter
from task_outbox.tenant_guard import OrganizationSuspendedError, require_active_organization
from task_outbox.tenant_units import (
    TenantDatabaseUnitError,
    announce_organization_bind,
    bind_organization_session,
    tenant_database_unit,
    tenant_database_unit_if_unbound,
)
from tenancy.context import clear_current_organization, set_current_organization_id

DEFAULT_LEASE_SECONDS = 300
DEFAULT_RETRY_DELAY_SECONDS = 60
MAX_RETRY_DELAY_SECONDS = 900
MAX_ATTEMPTS = 6

# D25 A9 (C2, docs/architecture/components/sqs-fair-queues.md): the run-lease
# must be sized per lane to match that lane's own SQS visibility timeout
# ("interactive 2m ... render 7.5h, under the 12h ceiling") so the row-side
# lease and the transport-side timeout agree by construction. A Task subclass
# only learns its claimed row's lane *after* claiming (see ClaimedWork.lane),
# but claim_work() needs lease_seconds as an input -- so lease sizing is keyed
# off a static `lane` class attribute each Task subclass declares (mirroring
# how task_routes already assigns each task name to one queue), never off
# ClaimedWork.lane. A subclass that declares no lane keeps DEFAULT_LEASE_SECONDS.
# Values are reasoned starting points (not measured durations), consistent in
# spirit with settings.CELERY_QUEUE_PROFILES's per-queue visibility_timeout
# values; heavy-render's cap is deliberately sized so base lease + max
# extension lands exactly on the doc's named 12h ceiling. Retune via env vars
# once real durations are observed.
LANE_LEASE_SECONDS: dict[str, int] = {
    WorkLane.INTERACTIVE: config("TASK_OUTBOX_LEASE_INTERACTIVE_SECONDS", default=120, cast=int),
    WorkLane.DEFAULT_BATCH: config(
        "TASK_OUTBOX_LEASE_DEFAULT_BATCH_SECONDS", default=3600, cast=int
    ),
    WorkLane.HEAVY_RENDER: config(
        "TASK_OUTBOX_LEASE_HEAVY_RENDER_SECONDS", default=25200, cast=int
    ),
    WorkLane.CRM_IO: config("TASK_OUTBOX_LEASE_CRM_IO_SECONDS", default=3600, cast=int),
    WorkLane.EMAIL_IO: config("TASK_OUTBOX_LEASE_EMAIL_IO_SECONDS", default=1800, cast=int),
    WorkLane.BEAT_FANOUT: config("TASK_OUTBOX_LEASE_BEAT_FANOUT_SECONDS", default=600, cast=int),
}

# D25 A10 (S4): heartbeat renewal needs a hard ceiling per lane, or a
# deadlocked/hung-but-heartbeating job never gets reclaimed. This is the
# maximum *additional* cumulative seconds heartbeat() may grant on top of a
# task's base outbox_lease_seconds -- generously above that lane's worst-case
# legitimate job length, not equal to it. heavy-render's base (25200s) + cap
# (18000s) equals 43200s = 12h, matching the transport-level ceiling named in
# sqs-fair-queues.md exactly.
LANE_MAX_LEASE_EXTENSION_SECONDS: dict[str, int] = {
    WorkLane.INTERACTIVE: config(
        "TASK_OUTBOX_LEASE_EXTENSION_INTERACTIVE_SECONDS", default=1800, cast=int
    ),
    WorkLane.DEFAULT_BATCH: config(
        "TASK_OUTBOX_LEASE_EXTENSION_DEFAULT_BATCH_SECONDS", default=7200, cast=int
    ),
    WorkLane.HEAVY_RENDER: config(
        "TASK_OUTBOX_LEASE_EXTENSION_HEAVY_RENDER_SECONDS", default=18000, cast=int
    ),
    WorkLane.CRM_IO: config("TASK_OUTBOX_LEASE_EXTENSION_CRM_IO_SECONDS", default=7200, cast=int),
    WorkLane.EMAIL_IO: config(
        "TASK_OUTBOX_LEASE_EXTENSION_EMAIL_IO_SECONDS", default=3600, cast=int
    ),
    WorkLane.BEAT_FANOUT: config(
        "TASK_OUTBOX_LEASE_EXTENSION_BEAT_FANOUT_SECONDS", default=1800, cast=int
    ),
}
DEFAULT_MAX_LEASE_EXTENSION_SECONDS = 1800

# Plain TaskOutboxTask runs run() INSIDE an open `transaction.atomic()` (see
# TaskOutboxTask.__call__). A lane whose base lease implies work longer than
# this would therefore hold a Postgres transaction -- and, once heartbeat()
# touches the row, an exclusive row lock -- open for hours, which stalls
# vacuum and pins a PgBouncer server connection. Such work belongs on
# SegmentedTaskOutboxTask, which runs run() outside any transaction and
# commits in short units.
#
# Deliberately set to one hour rather than something tighter: a lane's lease is
# sized for that lane's WORST case, so gating lower would reject a fast task
# that merely happens to sit in a slower lane. Only heavy-render (25200s)
# exceeds it today, which is exactly the pairing flagged in review.
MAX_OPEN_TRANSACTION_LEASE_SECONDS = config(
    "TASK_OUTBOX_MAX_OPEN_TRANSACTION_LEASE_SECONDS", default=3600, cast=int
)

logger = logging.getLogger(__name__)


class OutboxExecutionError(RuntimeError):
    pass


class OutboxDatabaseResolutionError(OutboxExecutionError):
    pass


class OutboxPayloadError(OutboxExecutionError):
    pass


class OutboxFenceLostError(OutboxExecutionError):
    pass


@dataclass
class _ExecutionContext:
    claimed: ClaimedWork
    using: str
    segmented: bool = False
    validated_authority: PreEffectAuthorityContextContract | None = None
    # Tracks the row's currently-fenced lease_expires_at. Starts equal to
    # claimed.lease_expires_at (the claim-time value; ClaimedWork itself stays
    # frozen/unchanged) and is advanced in place by a successful heartbeat()
    # renewal, so later fencing (_fenced_complete/_fenced_cancel/_fenced_rearm)
    # and any subsequent heartbeat() call fence against the latest known
    # value, not the stale claim-time one. A caller that never calls
    # heartbeat() sees no behavior change at all.
    current_lease_expires_at: datetime = field(init=False)
    cumulative_heartbeat_extension_seconds: int = field(init=False, default=0)

    def __post_init__(self) -> None:
        self.current_lease_expires_at = self.claimed.lease_expires_at


class RetryDisposition(dict[str, object]):
    """Retry outcome with typed attributes and a Celery-safe result payload."""

    def __init__(
        self,
        *,
        status: str,
        attempt_count: int,
        available_at: datetime | None,
    ) -> None:
        self.status = status
        self.attempt_count = attempt_count
        self.available_at = available_at
        super().__init__(
            status=status,
            attempt_count=attempt_count,
            available_at=available_at.isoformat() if available_at else None,
        )


class _OutboxRetrySignal(BaseException):
    def __init__(self, disposition: RetryDisposition):
        self.disposition = disposition


_execution_context: contextvars.ContextVar[_ExecutionContext | None] = contextvars.ContextVar(
    "task_outbox_execution_context", default=None
)


def _default_database_alias_resolver(_organization_id: UUID) -> str:
    alias = str(getattr(settings, "TASK_OUTBOX_DATABASE_ALIAS", "default") or "").strip()
    if not alias or alias not in connections.databases:
        raise OutboxDatabaseResolutionError("trusted task-outbox database alias is not configured")
    return alias


def _execution_alias() -> str:
    """The alias one delivery claims and executes on.

    ONE ALIAS, BECAUSE THERE IS ONE DATABASE. The source tree resolved this per
    delivery -- a trusted default alias, or a tenant's own database registered
    from a reference stamped on the message -- and carried a tier token so the
    router could follow the bind per model. Binah runs every organization's rows
    on one PostgreSQL database under row-level security
    (``binah/settings.py``: ``TENANT_DB_ROUTING_ENABLED = False``), so there is
    no residency to resolve, no reference to stamp and no token to publish. The
    accessor stays the source of the answer rather than a literal ``"default"``
    so a future second database is one function here and no call-site sweep.
    """

    return current_tenant_db_alias()


def _resolve_execution_alias(
    task: "TaskOutboxTask",
    ticket,
    headers,
) -> str:
    """Resolve the DB alias one delivery claims and executes on.

    ``task.database_alias_resolver`` remains the seam a task can override (it is
    also what the local test doubles replace), and it answers the one configured
    alias. The ``headers`` argument is kept because the envelope it comes from is
    still parsed by the caller; this build stamps no database reference.
    """

    return task.database_alias_resolver(ticket.org_id)


def _report_unclaimed_delivery(task: "TaskOutboxTask", ticket, *, using: str) -> None:
    """Say why a delivery claimed nothing; never changes what the worker does.

    A delivery that claims nothing returns ``None`` and is acknowledged. Almost
    every such delivery is a legitimate duplicate -- a replay after the row
    finished, or a republish after a release lease lapsed -- so the line is INFO
    and names the outbox ref, which is what an operator greps for.
    """

    logger.info(
        "task-outbox delivery of %s for organization %s (outbox %s) claimed nothing on %s "
        "(reason=claimed_nothing); acknowledged as a duplicate",
        task.name,
        ticket.org_id,
        ticket.outbox_ref,
        using,
    )


def _hydrate_payload(payload: object) -> tuple[list[object], dict[str, object]]:
    if not isinstance(payload, dict) or set(payload) != {"args", "kwargs"}:
        raise OutboxPayloadError("outbox payload must contain exactly args and kwargs")
    args = payload["args"]
    kwargs = payload["kwargs"]
    if not isinstance(args, list) or not isinstance(kwargs, dict):
        raise OutboxPayloadError("outbox payload args must be a list and kwargs an object")
    if not all(isinstance(key, str) for key in kwargs):
        raise OutboxPayloadError("outbox payload kwargs keys must be strings")
    return args, kwargs


def _safe_error_code(exc: BaseException | None, explicit: object = None) -> str:
    raw = explicit if explicit is not None else type(exc).__name__ if exc else "task_retry"
    normalized = re.sub(r"[^a-z0-9_.:-]+", "_", str(raw).strip().lower()).strip("_")
    return (normalized or "task_retry")[:120]


def _bounded_delay(value: object) -> int:
    if value is None:
        return DEFAULT_RETRY_DELAY_SECONDS
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("retry countdown must be a non-negative number")
    if value < 0:
        raise ValueError("retry countdown must be a non-negative number")
    return min(int(value), MAX_RETRY_DELAY_SECONDS)


def _bind_execution_scope(
    *,
    organization_id: UUID,
    using: str,
) -> None:
    connection = connections[using]
    if connection.vendor != "postgresql":
        raise OutboxExecutionError("task-outbox execution requires PostgreSQL")
    with connection.cursor() as cursor:
        cursor.execute("SELECT NULLIF(current_setting('app.org_id', true), '')")
        current = cursor.fetchone()[0]
        if current and current != str(organization_id):
            raise OutboxExecutionError("database transaction is bound to another organization")
        # Bind app.org_id UNCONDITIONALLY on BOTH the trusted-alias and tenant-DB
        # paths (transaction-local). This restores the pre-D22 unconditional
        # bind: the GUC must be set regardless of TENANT_RLS_ENABLED, because a
        # tenant database may enforce RLS POLICIES at the DB level even while the
        # app-side RLS flag is still off (the two flags are independent by
        # design, so the DB-bind can be soaked before RLS). Without this, a
        # flag-ON + TENANT_RLS_ENABLED=False worker would run run()'s reads and
        # the _fenced_complete UPDATE with app.org_id unset and match zero rows.
        # bind_organization_session no-ops when RLS is off, so it can NOT be the
        # sole bind on the tenant path.
        cursor.execute("SELECT set_config('app.org_id', %s, true)", [str(organization_id)])
    # ANNOUNCE THE UNCONDITIONAL BIND beside the raw write. The conflict check
    # above raised on a differing scope BEFORE the write, so the GUC holds
    # ``organization_id``. The raw set_config STAYS: bind_organization_session
    # no-ops when TENANT_RLS_ENABLED is off, so it can NOT be the sole bind on
    # the tenant path. This call sits inside the caller's atomic (the execution
    # atomic at the task body), which the announcement requires.
    announce_organization_bind(connection=connection, value=str(organization_id))
    # THE RAW WRITE IS DELIBERATE, AND IT IS PAIRED WITH THE SANCTIONED BINDER.
    # ``bind_organization_session`` returns early when ``TENANT_RLS_ENABLED`` is
    # off, and a deployment may enforce the policies at the database before the
    # app-side flag is on. So the worker asserts the transaction-local GUC
    # itself, then PUBLISHES the bind record through
    # :func:`announce_organization_bind` so the org-read tripwire can see it.
    # Announcing adds no second ``app.org_id`` writer.


def _fenced_complete(context: _ExecutionContext) -> None:
    claimed = context.claimed
    connection = connections[context.using]
    table = connection.ops.quote_name(TaskOutbox._meta.db_table)
    q = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            UPDATE {table}
               SET {q('status')} = %s,
                   {q('completed_at')} = statement_timestamp(),
                   {q('lease_expires_at')} = NULL,
                   {q('updated_at')} = statement_timestamp()
             WHERE {q('id')} = %s
               AND {q('organization_id')} = %s
               AND {q('task_name')} = %s
               AND {q('status')} = %s
               AND {q('started_at')} = %s
               AND {q('lease_expires_at')} = %s
               AND {q('lease_expires_at')} > statement_timestamp()
            """,
            [
                WorkStatus.DONE,
                claimed.outbox_ref,
                claimed.org_id,
                claimed.task_name,
                WorkStatus.RUNNING,
                claimed.started_at,
                context.current_lease_expires_at,
            ],
        )
        if cursor.rowcount != 1:
            raise OutboxFenceLostError("completion fence is stale or its lease expired")


def _fenced_cancel(
    context: _ExecutionContext,
    *,
    safe_error_code: str,
) -> None:
    """Terminally cancel a live claim on an authority or task refusal."""

    claimed = context.claimed
    connection = connections[context.using]
    table = connection.ops.quote_name(TaskOutbox._meta.db_table)
    q = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            UPDATE {table}
               SET {q('status')} = %s,
                   {q('safe_error_code')} = %s,
                   {q('completed_at')} = statement_timestamp(),
                   {q('lease_expires_at')} = NULL,
                   {q('updated_at')} = statement_timestamp()
             WHERE {q('id')} = %s
               AND {q('organization_id')} = %s
               AND {q('task_name')} = %s
               AND {q('status')} = %s
               AND {q('started_at')} = %s
               AND {q('lease_expires_at')} = %s
               AND {q('lease_expires_at')} > statement_timestamp()
            """,
            [
                WorkStatus.CANCELLED,
                safe_error_code,
                claimed.outbox_ref,
                claimed.org_id,
                claimed.task_name,
                WorkStatus.RUNNING,
                claimed.started_at,
                context.current_lease_expires_at,
            ],
        )
        if cursor.rowcount != 1:
            raise OutboxFenceLostError("cancellation fence is stale or its lease expired")


def _notify_authority_denial(
    context: _ExecutionContext,
    *,
    reason_code: str,
) -> None:
    claimed = context.claimed
    if claimed.authority_ref is None:
        return
    notify_denied_authority_work(
        DeniedAuthorityWork(
            org_id=claimed.org_id,
            outbox_ref=claimed.outbox_ref,
            task_name=claimed.task_name,
            request_hash=claimed.request_hash,
            authority_ref=claimed.authority_ref,
            reason_code=reason_code,
        )
    )


#: FAULT-4 (A2): the shortest claim lease a task may ask for. The claim-to-extend
#: step is one tenant unit, so 30 s leaves room for a slow connect retry.
MIN_FIRST_CLAIM_LEASE_SECONDS = 30


def first_claim_lease_seconds(full_lease_seconds: int, first_lease_seconds: Any) -> int:
    """The lease the claim statement takes: the short first lease, bounded, or the full one.

    0, a bad value, or a value at or above the full lease means "claim the full lease".
    """

    full = int(full_lease_seconds)
    try:
        first = int(first_lease_seconds) if not isinstance(first_lease_seconds, bool) else 0
    except (TypeError, ValueError):
        first = 0
    if first <= 0 or first >= full:
        return full
    return min(full, max(MIN_FIRST_CLAIM_LEASE_SECONDS, first))


def _fenced_heartbeat(context: _ExecutionContext, *, extend_seconds: int) -> datetime:
    """Renew a still-live lease by extending lease_expires_at forward.

    Same optimistic-lock pattern as the other fenced functions: the fence
    predicate matches on the execution context's currently tracked
    ``current_lease_expires_at`` (the original claim value, or the most
    recently confirmed heartbeat renewal), so a heartbeat lost to a
    concurrent sweep/re-claim raises exactly like the other fenced functions
    rather than silently extending a lease that no longer belongs to this
    worker. On success, advances ``context.current_lease_expires_at`` so the
    next fenced call (another heartbeat, or completion/cancel/retry) fences
    against the newly renewed value.
    """

    if (
        isinstance(extend_seconds, bool)
        or not isinstance(extend_seconds, int)
        or extend_seconds <= 0
    ):
        raise ValueError("extend_seconds must be a positive integer")

    claimed = context.claimed
    connection = connections[context.using]
    table = connection.ops.quote_name(TaskOutbox._meta.db_table)
    q = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            UPDATE {table}
               SET {q('lease_expires_at')} =
                       statement_timestamp() + make_interval(secs => %s),
                   {q('updated_at')} = statement_timestamp()
             WHERE {q('id')} = %s
               AND {q('organization_id')} = %s
               AND {q('task_name')} = %s
               AND {q('status')} = %s
               AND {q('started_at')} = %s
               AND {q('lease_expires_at')} = %s
               AND {q('lease_expires_at')} > statement_timestamp()
            RETURNING {q('lease_expires_at')}
            """,
            [
                extend_seconds,
                claimed.outbox_ref,
                claimed.org_id,
                claimed.task_name,
                WorkStatus.RUNNING,
                claimed.started_at,
                context.current_lease_expires_at,
            ],
        )
        row = cursor.fetchone()
    if row is None:
        raise OutboxFenceLostError("heartbeat fence is stale or its lease expired")
    context.current_lease_expires_at = row[0]
    return context.current_lease_expires_at


def _fenced_lease_probe(context: _ExecutionContext) -> None:
    """Raise :class:`OutboxFenceLostError` unless this delivery still owns its row.

    READ-ONLY. The predicate is the one :func:`_fenced_heartbeat` and
    :func:`_fenced_complete` write under, so a probe that passes means the next
    fenced write would match the same row. It extends nothing and spends none of
    the lane's heartbeat budget.
    """

    claimed = context.claimed
    connection = connections[context.using]
    table = connection.ops.quote_name(TaskOutbox._meta.db_table)
    q = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT 1
              FROM {table}
             WHERE {q('id')} = %s
               AND {q('organization_id')} = %s
               AND {q('task_name')} = %s
               AND {q('status')} = %s
               AND {q('started_at')} = %s
               AND {q('lease_expires_at')} = %s
               AND {q('lease_expires_at')} > statement_timestamp()
            """,
            [
                claimed.outbox_ref,
                claimed.org_id,
                claimed.task_name,
                WorkStatus.RUNNING,
                claimed.started_at,
                context.current_lease_expires_at,
            ],
        )
        row = cursor.fetchone()
    if row is None:
        raise OutboxFenceLostError("claim fence is stale or its lease expired")


def _fenced_park_write(
    context: _ExecutionContext,
    *,
    delay_seconds: int,
    safe_error_code: str,
) -> tuple[str, int, datetime, datetime]:
    """Fenced re-arm of the claimed row WITHOUT spending an attempt.

    For a fault outside the task (its database or cache is down): the row goes
    back to ``retry_pending`` after ``delay_seconds`` with ``attempt_count``
    unchanged, so the task's own retry budget (and the poison ceiling) is kept
    for the task's own failures. It can never poison. The caller bounds how long
    it parks (a Research child ends after its outage limit); this write only
    re-arms. Same fence as :func:`_fenced_rearm_write`.
    """
    claimed = context.claimed
    connection = connections[context.using]
    table = connection.ops.quote_name(TaskOutbox._meta.db_table)
    q = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            WITH retry_clock AS MATERIALIZED (SELECT statement_timestamp() AS retried_at)
            UPDATE {table} AS work
               SET {q('status')} = %s,
                   {q('available_at')} = clock.retried_at + make_interval(secs => %s),
                   {q('safe_error_code')} = %s,
                   {q('released_at')} = NULL,
                   {q('started_at')} = NULL,
                   {q('lease_expires_at')} = NULL,
                   {q('completed_at')} = NULL,
                   {q('updated_at')} = clock.retried_at
              FROM retry_clock AS clock
             WHERE work.{q('id')} = %s
               AND work.{q('organization_id')} = %s
               AND work.{q('task_name')} = %s
               AND work.{q('status')} = %s
               AND work.{q('started_at')} = %s
               AND work.{q('lease_expires_at')} = %s
               AND work.{q('lease_expires_at')} > clock.retried_at
            RETURNING work.{q('status')}, work.{q('attempt_count')},
                      work.{q('available_at')}, clock.retried_at
            """,
            [
                WorkStatus.RETRY_PENDING,
                delay_seconds,
                safe_error_code,
                claimed.outbox_ref,
                claimed.org_id,
                claimed.task_name,
                WorkStatus.RUNNING,
                claimed.started_at,
                context.current_lease_expires_at,
            ],
        )
        row = cursor.fetchone()
    if row is None:
        raise OutboxFenceLostError("park fence is stale or its lease expired")
    status, attempt_count, available_at, retried_at = row
    return status, attempt_count, available_at, retried_at


def _fenced_rearm_write(
    context: _ExecutionContext,
    *,
    delay_seconds: int,
    safe_error_code: str,
) -> tuple[str, int, datetime, datetime]:
    """Fenced re-arm/poison of the claimed row plus its dead-letter write.

    Splits out of :func:`_fenced_rearm` because the misbound-authority
    disposition needs the WRITE without the handler notify. The UPDATE is
    bounded by construction: below the attempt ceiling it re-arms the row to
    ``retry_pending`` (attempt + 1) so a transient cause gets bounded
    retries, and at the ceiling it terminalizes the row as ``poisoned`` and
    writes the one immutable dead-letter snapshot alongside -- inside the
    same transaction, so the cross-tenant evidence survives.

    Deliberately NO ``notify_poisoned_authority_work`` here: the registered
    engine-stage poison handler re-raises ``InvalidAuthorityBinding`` for a
    run it cannot see (``command_center.runtime_service``), which would roll
    this write -- the dead letter included -- back. The full
    :func:`_fenced_rearm` performs that notify itself after this write.
    """
    claimed = context.claimed
    connection = connections[context.using]
    table = connection.ops.quote_name(TaskOutbox._meta.db_table)
    q = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            WITH retry_clock AS MATERIALIZED (SELECT statement_timestamp() AS retried_at)
            UPDATE {table} AS work
               SET {q('status')} = CASE
                       WHEN work.{q('attempt_count')} + 1 >= %s THEN %s ELSE %s END,
                   {q('attempt_count')} = work.{q('attempt_count')} + 1,
                   {q('available_at')} = CASE
                       WHEN work.{q('attempt_count')} + 1 >= %s THEN work.{q('available_at')}
                       ELSE clock.retried_at + make_interval(secs => %s) END,
                   {q('safe_error_code')} = %s,
                   {q('released_at')} = NULL,
                   {q('started_at')} = NULL,
                   {q('lease_expires_at')} = NULL,
                   {q('completed_at')} = CASE
                       WHEN work.{q('attempt_count')} + 1 >= %s THEN clock.retried_at
                       ELSE NULL END,
                   {q('updated_at')} = clock.retried_at
              FROM retry_clock AS clock
             WHERE work.{q('id')} = %s
               AND work.{q('organization_id')} = %s
               AND work.{q('task_name')} = %s
               AND work.{q('status')} = %s
               AND work.{q('started_at')} = %s
               AND work.{q('lease_expires_at')} = %s
               AND work.{q('lease_expires_at')} > clock.retried_at
            RETURNING work.{q('status')}, work.{q('attempt_count')},
                      work.{q('available_at')}, clock.retried_at
            """,
            [
                MAX_ATTEMPTS,
                WorkStatus.POISONED,
                WorkStatus.RETRY_PENDING,
                MAX_ATTEMPTS,
                delay_seconds,
                safe_error_code,
                MAX_ATTEMPTS,
                claimed.outbox_ref,
                claimed.org_id,
                claimed.task_name,
                WorkStatus.RUNNING,
                claimed.started_at,
                context.current_lease_expires_at,
            ],
        )
        row = cursor.fetchone()
    if row is None:
        raise OutboxFenceLostError("retry fence is stale or its lease expired")
    status, attempt_count, available_at, retried_at = row
    if status == WorkStatus.POISONED:
        TaskOutboxDeadLetter.all_objects.using(context.using).get_or_create(
            organization_id=claimed.org_id,
            source_outbox_id=claimed.outbox_ref,
            defaults={
                "safe_snapshot": {
                    "outbox_ref": str(claimed.outbox_ref),
                    "final_attempt_count": MAX_ATTEMPTS,
                    "final_status": WorkStatus.POISONED,
                },
                "error_history": [
                    {
                        "code": safe_error_code,
                        "attempt": MAX_ATTEMPTS,
                        "at": retried_at.isoformat(),
                    }
                ],
                "poisoned_at": retried_at,
            },
        )
    return status, attempt_count, available_at, retried_at


def _fenced_rearm(
    context: _ExecutionContext,
    *,
    delay_seconds: int,
    safe_error_code: str,
    consume_attempt: bool = True,
) -> RetryDisposition:
    """Re-arm the claimed row through :func:`_fenced_rearm_write`, then notify.

    ``consume_attempt=False`` parks the row instead (:func:`_fenced_park_write`):
    same delay and authority check, no attempt spent, never poisoned.
    """
    claimed = context.claimed
    write = _fenced_rearm_write if consume_attempt else _fenced_park_write
    status, attempt_count, available_at, retried_at = write(
        context,
        delay_seconds=delay_seconds,
        safe_error_code=safe_error_code,
    )
    if status == WorkStatus.POISONED:
        if claimed.authority_ref is not None:
            notify_poisoned_authority_work(
                PoisonedAuthorityWork(
                    org_id=claimed.org_id,
                    outbox_ref=claimed.outbox_ref,
                    task_name=claimed.task_name,
                    request_hash=claimed.request_hash,
                    authority_ref=claimed.authority_ref,
                    safe_error_code=safe_error_code,
                    attempt_count=attempt_count,
                )
            )
        else:
            # A row without authority has no policy owner, so its task owner
            # gets the terminal notice. The caller's transaction on
            # ``context.using`` is still open here, so a raising handler rolls
            # back this poison write and the dead letter above.
            notify_poisoned_task_work(
                PoisonedTaskWork(
                    org_id=claimed.org_id,
                    outbox_ref=claimed.outbox_ref,
                    task_name=claimed.task_name,
                )
            )
    disposition = RetryDisposition(
        status=status,
        attempt_count=attempt_count,
        available_at=available_at,
    )
    if status != WorkStatus.RETRY_PENDING or claimed.authority_ref is None:
        return disposition
    try:
        validate_pre_effect_authority(
            org_id=claimed.org_id,
            principal=claimed.principal,
            authority_ref=claimed.authority_ref,
        )
    except AuthorityEffectAlreadySatisfied:
        return disposition
    except AuthorityValidationDenied as exc:
        cancelled_at = timezone.now()
        updated = (
            TaskOutbox.all_objects.using(context.using)
            .filter(
                id=claimed.outbox_ref,
                organization_id=claimed.org_id,
                task_name=claimed.task_name,
                status=WorkStatus.RETRY_PENDING,
                attempt_count=attempt_count,
            )
            .update(
                status=WorkStatus.CANCELLED,
                safe_error_code=_safe_error_code(exc, exc.reason_code),
                released_at=None,
                started_at=None,
                lease_expires_at=None,
                completed_at=cancelled_at,
                updated_at=cancelled_at,
            )
        )
        if updated != 1:
            raise OutboxFenceLostError("authority-denied retry lost its transaction fence")
        _notify_authority_denial(context, reason_code=exc.reason_code)
        return RetryDisposition(
            status=WorkStatus.CANCELLED,
            attempt_count=attempt_count,
            available_at=None,
        )
    return disposition


#: ``safe_error_code`` stamped on a row whose claimed authority ref does not
#: bind. Terminal only through the bounded path below, never a first-failure
#: cancel.
MISBOUND_AUTHORITY_SAFE_ERROR_CODE = "authority_binding_invalid"


def _dispose_misbound_authority(context: _ExecutionContext, exc: Exception) -> None:
    """Bounded disposition for a claimed row whose authority ref does not bind.

    NO first-failure terminal cancel: a terminal cancel on the first
    ``InvalidAuthorityBinding`` would destroy the cross-tenant signal on a
    cause that has not been proven persistent (a transient or poisoned
    delivery raises the same alarm). Instead the row goes through the SAME
    fenced re-arm/poison write the in-task retry path uses
    (:func:`_fenced_rearm_write`): bounded retries below the attempt ceiling
    -- so persistence is proven on the row's own attempt count, and a
    transient cause self-heals -- and, at the ceiling, a terminal POISON
    whose immutable dead-letter snapshot is written alongside, retaining the
    evidence. No handler notify fires for it: the engine-stage poison
    handler re-raises for a run it cannot see and would roll the snapshot
    back (see :func:`_fenced_rearm_write`).

    The caller sets its misbound flag and re-raises the alarm AFTER the
    surrounding transaction commits, so the alarm stays sharp and the
    disposition survives.
    """
    claimed = context.claimed
    logger.error(
        "task-outbox delivery found a claimed row whose authority ref does "
        "not bind: outbox_ref=%s organization_id=%s task_name=%s "
        "error=%s: %s. The row is re-armed below the attempt ceiling or "
        "poisoned with its dead-letter snapshot at the ceiling; the alarm "
        "re-raises after this transaction commits.",
        claimed.outbox_ref,
        claimed.org_id,
        claimed.task_name,
        type(exc).__name__,
        exc,
        exc_info=True,
    )
    _fenced_rearm_write(
        context,
        delay_seconds=DEFAULT_RETRY_DELAY_SECONDS,
        safe_error_code=MISBOUND_AUTHORITY_SAFE_ERROR_CODE,
    )


class TaskOutboxTask(Task):
    """Strict broker execution for migrated tasks; legacy direct calls remain unchanged."""

    abstract = True
    # Static per-task classification, never derived from a claimed row (see
    # LANE_LEASE_SECONDS above). A subclass declares this -- either as a plain
    # class attribute (`class Foo(TaskOutboxTask): lane = WorkLane.CRM_IO`) or
    # as a `@shared_task(base=TaskOutboxTask, lane=WorkLane.CRM_IO, ...)`
    # kwarg, since Celery's task decorator dynamically subclasses `base` with
    # every extra kwarg folded into that subclass's own namespace -- and
    # __init_subclass__ below derives outbox_lease_seconds/
    # lane_max_lease_extension_seconds from it. Leaving lane unset (the
    # default for every task migrated before this slice) keeps exactly the
    # previous fixed-300s/no-cap behavior; an existing explicit
    # outbox_lease_seconds override on a subclass is never touched.
    lane: str | None = None
    outbox_lease_seconds = DEFAULT_LEASE_SECONDS
    lane_max_lease_extension_seconds: int = DEFAULT_MAX_LEASE_EXTENSION_SECONDS
    #: This base wraps run() in `transaction.atomic()`. SegmentedTaskOutboxTask
    #: overrides it to False. Read by __init_subclass__'s long-lane guard and by
    #: heartbeat(), both of which are unsafe while a transaction stays open.
    #: A class attribute rather than an isinstance check because
    #: __init_subclass__ runs before SegmentedTaskOutboxTask itself exists.
    outbox_runs_in_open_transaction: bool = True
    database_alias_resolver: Callable[[UUID], str] = staticmethod(_default_database_alias_resolver)

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        declared_lane = cls.__dict__.get("lane")
        if declared_lane is None:
            return
        if "outbox_lease_seconds" not in cls.__dict__:
            cls.outbox_lease_seconds = LANE_LEASE_SECONDS.get(declared_lane, DEFAULT_LEASE_SECONDS)
        if "lane_max_lease_extension_seconds" not in cls.__dict__:
            cls.lane_max_lease_extension_seconds = LANE_MAX_LEASE_EXTENSION_SECONDS.get(
                declared_lane, DEFAULT_MAX_LEASE_EXTENSION_SECONDS
            )
        # Refuse a long lane on a base that holds a transaction open for the
        # whole of run(). Fails at class-definition time -- i.e. at import,
        # loudly, in every environment including tests -- rather than silently
        # pinning a connection for hours in production.
        if (
            cls.outbox_runs_in_open_transaction
            and cls.outbox_lease_seconds > MAX_OPEN_TRANSACTION_LEASE_SECONDS
        ):
            raise OutboxExecutionError(
                f"{cls.__name__} declares lane {declared_lane!r} "
                f"(lease {cls.outbox_lease_seconds}s), which exceeds the "
                f"{MAX_OPEN_TRANSACTION_LEASE_SECONDS}s ceiling for a base that runs "
                "run() inside an open transaction. Use SegmentedTaskOutboxTask, "
                "which runs outside any transaction and commits in short units."
            )

    def _is_broker_delivery(self) -> bool:
        return not bool(getattr(self.request, "called_directly", True))

    def __call__(self, *args, **kwargs):
        if not is_migrated_task(self.name):
            return super().__call__(*args, **kwargs)
        if not self._is_broker_delivery():
            # A DIRECT CALL RUNS UNCLAIMED, AND THAT IS HONEST HERE. The source
            # refused a direct call of a migrated task only when tenant database
            # routing was on and nothing was bound, because the body would then
            # have read the wrong database. Binah has one database, so an
            # in-process call lands where its rows are; what it does NOT get is
            # the claim, the lease and the fence, and that is the caller's
            # bargain -- stated on the class, not silently taken.
            return super().__call__(*args, **kwargs)
        if is_segmented_migrated_task(self.name):
            raise OutboxExecutionError("segmented migrated task requires SegmentedTaskOutboxTask")

        headers = getattr(self.request, "headers", None) or {}
        ticket = parse_migrated_envelope(
            task_name=self.name,
            args=args,
            kwargs=kwargs,
            headers=headers,
        )
        using = _resolve_execution_alias(self, ticket, headers)
        if using not in connections.databases:
            raise OutboxDatabaseResolutionError("resolver returned an unconfigured database alias")
        claimed = claim_work(
            organization_id=ticket.org_id,
            outbox_ref=ticket.outbox_ref,
            task_name=ticket.task_name,
            using=using,
            lease_seconds=self.outbox_lease_seconds,
        )
        if claimed is None:
            _report_unclaimed_delivery(self, ticket, using=using)
            return None
        hydrated_args, hydrated_kwargs = _hydrate_payload(claimed.payload)
        context = _ExecutionContext(claimed=claimed, using=using)
        token = _execution_context.set(context)
        set_current_organization_id(ticket.org_id)
        authority_denial: AuthorityValidationDenied | OrganizationSuspendedError | None = None
        #: A misbound or malformed authority ref is a data-integrity alarm
        #: (:class:`InvalidAuthorityBinding`). The disposition is BOUNDED, not
        #: a first-failure cancel: the claimed row is re-armed below the
        #: attempt ceiling, and poisoned WITH its dead-letter snapshot at the
        #: ceiling (see :func:`_dispose_misbound_authority`), and the alarm
        #: RE-RAISES after the atomic commits so it stays sharp. Never call
        #: the denied-authority notify for it: that handler re-raises for a
        #: run it cannot see and would roll the disposition back.
        authority_binding_misbound: InvalidAuthorityBinding | None = None
        authority_reconciled = False
        try:
            # ONE ATOMIC AND ONE BIND. ``run()``, the authority hooks, the
            # tenant guard's read and the completion/cancel fences all resolve
            # the same alias and the same ``app.org_id``.
            with transaction.atomic(using=using):
                _bind_execution_scope(organization_id=ticket.org_id, using=using)
                try:
                    # D25 A10 (B2/S3): re-check active/suspended status right
                    # after claim, before authority validation or run() --
                    # claim-time admission and the roster cache upstream are
                    # efficiency-only, never the enforcement point.
                    try:
                        require_active_organization(claimed.org_id)
                    except OrganizationSuspendedError as exc:
                        _fenced_cancel(context, safe_error_code="tenant_suspended")
                        authority_denial = exc
                    else:
                        # Celery's Task.__call__ creates a fresh request with retries=0.
                        # Rebuild that short-lived request explicitly so legacy task
                        # bodies see the durable row attempt count and keep their
                        # existing exponential-delay calculations monotonic.
                        self.push_request(
                            args=tuple(hydrated_args),
                            kwargs=hydrated_kwargs,
                            retries=claimed.attempt_count,
                            headers=headers,
                            called_directly=False,
                        )
                        try:
                            authority_context = validate_pre_effect_authority(
                                org_id=claimed.org_id,
                                principal=claimed.principal,
                                authority_ref=claimed.authority_ref,
                            )
                        except AuthorityEffectAlreadySatisfied:
                            authority_reconciled = True
                        except AuthorityValidationDenied as exc:
                            _fenced_cancel(
                                context,
                                safe_error_code=_safe_error_code(
                                    exc,
                                    exc.reason_code,
                                ),
                            )
                            _notify_authority_denial(
                                context,
                                reason_code=exc.reason_code,
                            )
                            authority_denial = exc
                        except InvalidAuthorityBinding as exc:
                            # BOUNDED DISPOSITION, THEN RE-RAISE. This except
                            # attaches only to the claim validation above:
                            # run(), finalize_post_effect_authority and the
                            # poison path run in the else clause or outside
                            # this try, so their alarms keep escaping
                            # untouched. No first-failure terminal cancel:
                            # the row is re-armed below the attempt ceiling
                            # and poisoned WITH its dead-letter snapshot at
                            # the ceiling (see _dispose_misbound_authority),
                            # inside this atomic so the disposition commits
                            # before the raise below.
                            _dispose_misbound_authority(context, exc)
                            authority_binding_misbound = exc
                        else:
                            require_post_effect_authority_finalizer(authority_context)
                            result = self.run(*hydrated_args, **hydrated_kwargs)
                            finalize_post_effect_authority(
                                authority_context,
                                outcome=AuthorityEffectOutcome.SUCCEEDED,
                            )
                        finally:
                            self.pop_request()
                except _OutboxRetrySignal as signal:
                    return signal.disposition
                if authority_denial is None and authority_binding_misbound is None:
                    _fenced_complete(context)
            # Raise AFTER the atomic exits so the cite-stale commit survives
            # the raise and the alarm still escapes to the worker's retry
            # policy. A re-raise inside the atomic would roll the cancel back
            # and the row would loop forever.
            if authority_binding_misbound is not None:
                raise authority_binding_misbound
            if authority_denial is not None:
                raise authority_denial
            if authority_reconciled:
                return None
            return result
        finally:
            clear_current_organization()
            _execution_context.reset(token)

    def retry(
        self,
        args=None,
        kwargs=None,
        exc=None,
        throw=True,
        eta=None,
        countdown=None,
        max_retries=None,
        **options,
    ):
        # ``consume_attempt=False``: a fault outside the task (its database or
        # cache is down) parks the row without spending an attempt. Only the
        # durable outbox path honours it; a plain Celery retry has no attempt
        # counter of ours to spare.
        consume_attempt = bool(options.pop("consume_attempt", True))
        context = _execution_context.get()
        if context is None:
            return super().retry(
                args=args,
                kwargs=kwargs,
                exc=exc,
                throw=throw,
                eta=eta,
                countdown=countdown,
                max_retries=max_retries,
                **options,
            )
        if args is not None or kwargs is not None or eta is not None:
            raise ValueError("outbox retry re-arms the durable row and cannot replace its payload")
        safe_code = _safe_error_code(exc, options.pop("safe_error_code", None))
        if options:
            unsupported = ", ".join(sorted(options))
            raise ValueError(f"unsupported outbox retry options: {unsupported}")
        if context.segmented:
            with tenant_database_unit(context.claimed.org_id, using=context.using):
                disposition = _fenced_rearm(
                    context,
                    delay_seconds=_bounded_delay(countdown),
                    safe_error_code=safe_code,
                    consume_attempt=consume_attempt,
                )
        else:
            disposition = _fenced_rearm(
                context,
                delay_seconds=_bounded_delay(countdown),
                safe_error_code=safe_code,
                consume_attempt=consume_attempt,
            )
        raise _OutboxRetrySignal(disposition)

    def heartbeat(self, *, extend_seconds: int | None = None) -> datetime:
        """Renew this task's own claimed lease from inside ``run()``.

        Mirrors how ``retry()`` reaches the active ``_ExecutionContext``:
        callable only while a task-outbox row is claimed and running, never
        outside broker execution. Defaults ``extend_seconds`` to one more full
        ``outbox_lease_seconds`` window, clamped to whatever budget remains
        under ``lane_max_lease_extension_seconds`` -- never requests more than
        is actually available, so it is safe to call with no arguments on
        every lane, including ones (e.g. heavy-render) whose base lease is
        itself larger than the per-lane extension cap. A caller may still pass
        an explicit smaller value for a tighter heartbeat cadence. D25 A10
        (S4): cumulative renewal across the whole execution is capped at
        ``lane_max_lease_extension_seconds`` -- once that budget is fully
        consumed, this raises rather than silently granting an unbounded
        extension, so a hung-but-heartbeating task is still eventually
        reclaimed by the sweeper. Raises :class:`OutboxFenceLostError` if the
        lease was already lost to a concurrent sweep/re-claim.
        """

        context = _execution_context.get()
        if context is None:
            raise OutboxExecutionError(
                "heartbeat() may only be called during task-outbox execution"
            )
        if extend_seconds is None:
            remaining_budget = (
                self.lane_max_lease_extension_seconds
                - context.cumulative_heartbeat_extension_seconds
            )
            if remaining_budget <= 0:
                raise OutboxExecutionError(
                    "heartbeat renewal exceeds this lane's hard maximum total extension"
                )
            amount = min(self.outbox_lease_seconds, remaining_budget)
        else:
            amount = extend_seconds
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise ValueError("extend_seconds must be a positive integer")
        projected_total = context.cumulative_heartbeat_extension_seconds + amount
        if projected_total > self.lane_max_lease_extension_seconds:
            raise OutboxExecutionError(
                "heartbeat renewal exceeds this lane's hard maximum total extension"
            )
        if not context.segmented:
            # Refuse rather than renew. Under this base, run() executes inside
            # `transaction.atomic()`, so the UPDATE below would land in that
            # still-open transaction: the new lease_expires_at stays invisible
            # to every other connection until the task commits, and the write
            # takes an exclusive row lock that sweep_expired_work's
            # `FOR UPDATE SKIP LOCKED` then skips -- so a task that heartbeats
            # once and then hangs is never reclaimed at all, the exact opposite
            # of what heartbeating is for. Single-connection unit tests cannot
            # see this because they read their own uncommitted writes.
            #
            # Committing on a second connection would fix visibility but still
            # leave run() inside a multi-hour transaction, so the honest answer
            # is: long work belongs on SegmentedTaskOutboxTask, which already
            # renews correctly inside its own short committing units.
            raise OutboxExecutionError(
                "heartbeat() is not supported on TaskOutboxTask: run() executes inside "
                "an open transaction, so a renewed lease would be invisible to the "
                "sweeper and the row lock would make a hung task unreclaimable. Use "
                "SegmentedTaskOutboxTask for work long enough to need lease renewal."
            )
        with tenant_database_unit(context.claimed.org_id, using=context.using):
            new_lease_expires_at = _fenced_heartbeat(context, extend_seconds=amount)
        context.cumulative_heartbeat_extension_seconds = projected_total
        return new_lease_expires_at

    @property
    def current_outbox_ref(self) -> UUID:
        """The outbox_ref of the row this delivery is currently executing.

        Mirrors how heartbeat()/retry() reach the active _ExecutionContext:
        readable only while a task-outbox row is claimed and running, never
        outside broker execution. Intended for leaf tasks that need a stable,
        per-delivery identifier to key an effect-once reservation on (see
        task_outbox.effect_once.reserve_or_get_receipt) without depending on
        any non-deterministic value computed inside run().
        """

        context = _execution_context.get()
        if context is None:
            raise OutboxExecutionError(
                "current_outbox_ref may only be read during task-outbox execution"
            )
        return context.claimed.outbox_ref


class SegmentedTaskOutboxTask(TaskOutboxTask):
    """Task-outbox execution for long-running, durable, idempotent work.

    Unlike :class:`TaskOutboxTask`, this base never holds a database
    transaction open while ``run()`` waits for a provider, model, tool, or
    network stream. Claim, authority validation, retry re-arm, authority
    finalization, and completion each remain fenced by short tenant database
    units. The durable payload is still hydrated exclusively from
    :class:`TaskOutbox`; the broker carries only the registered ``SlimTicket``.

    Subclasses must make work performed by ``run()`` independently durable and
    idempotent because its effects cannot be rolled back with the later
    completion fence. They should choose an ``outbox_lease_seconds`` long enough
    for their bounded execution and check domain cancellation between stages.
    Existing tasks remain on :class:`TaskOutboxTask` and retain their original
    single-transaction semantics.
    """

    abstract = True
    #: run() executes outside any transaction here, so heartbeat() renewals
    #: commit in their own short units and long lanes are safe on this base.
    outbox_runs_in_open_transaction = False
    #: FAULT-4 (row A2). Seconds of the CLAIM lease; 0 = claim with the full
    #: ``outbox_lease_seconds`` (the old behaviour). When set, the claim takes
    #: this short lease and the worker extends it to the full lease (one fenced
    #: heartbeat) before any work. A claim whose result was lost (the connection
    #: dropped after the UPDATE committed) is then swept back after this short
    #: lease, not after the full one. The fence keeps it idempotent: a worker
    #: that extends late finds the row re-claimed and does no work.
    outbox_first_lease_seconds = 0

    def require_claimed_authority(self) -> PreEffectAuthorityContextContract | None:
        """Read the authority validated for this delivery, or None for a direct call."""
        context = _execution_context.get()
        if context is None or not context.segmented or context.claimed.task_name != self.name:
            return None
        if context.validated_authority is None:
            raise AuthorityValidationDenied(reason_code="claimed_authority_missing")
        return context.validated_authority

    def require_live_claim(self) -> None:
        """Raise :class:`OutboxFenceLostError` when this delivery lost its claimed row.

        A read-only fence check for a long ``run()`` that works in many short
        units: call it between units and stop when it raises, because a sweep
        or a re-claim has handed the row to another worker. Unlike
        :meth:`heartbeat` it does not extend the lease and spends none of the
        lane's cumulative extension budget, so it is safe to call often.

        A direct (non-broker) call has no claimed row and returns at once, and so
        does a call for another task than the one this delivery claimed.

        ``tenant_database_unit_if_unbound``, NOT ``tenant_database_unit`` as in
        :meth:`heartbeat`: this is called between the units of a running
        ``run()``, and the plain unit would clear the ambient organization that
        the rest of ``run()`` still reads.
        """

        context = _execution_context.get()
        if context is None or not context.segmented or context.claimed.task_name != self.name:
            return
        with tenant_database_unit_if_unbound(context.claimed.org_id, using=context.using):
            _fenced_lease_probe(context)

    def reject_claimed_delivery(self, failure: Exception, *, reason_code: str) -> NoReturn:
        """Settle an opted-in task refusal and raise its original failure."""
        context = _execution_context.get()
        if context is not None and context.segmented and context.claimed.task_name == self.name:
            organization_id = context.claimed.org_id
            safe_code = _safe_error_code(failure, reason_code)
            try:
                with tenant_database_unit(organization_id, using=context.using):
                    _fenced_cancel(context, safe_error_code=safe_code)
                    if context.validated_authority is not None:
                        _notify_authority_denial(context, reason_code=safe_code)
            except Exception as settlement_error:
                raise failure from settlement_error
        raise failure

    def __call__(self, *args, **kwargs):
        if not is_migrated_task(self.name) or not self._is_broker_delivery():
            return super().__call__(*args, **kwargs)
        if not is_segmented_migrated_task(self.name):
            raise OutboxExecutionError(
                "SegmentedTaskOutboxTask requires a registered segmented task name"
            )

        headers = getattr(self.request, "headers", None) or {}
        ticket = parse_migrated_envelope(
            task_name=self.name,
            args=args,
            kwargs=kwargs,
            headers=headers,
        )
        # Segmented execution binds app.org_id through
        # ``tenant_database_unit(..., using=using)`` (its first statement is the
        # sanctioned GUC binder) and ``set_current_organization_id`` for run().
        using = _resolve_execution_alias(self, ticket, headers)
        if using not in connections.databases:
            raise OutboxDatabaseResolutionError("resolver returned an unconfigured database alias")
        claim_lease = first_claim_lease_seconds(
            self.outbox_lease_seconds, self.outbox_first_lease_seconds
        )
        claimed = claim_work(
            organization_id=ticket.org_id,
            outbox_ref=ticket.outbox_ref,
            task_name=ticket.task_name,
            using=using,
            lease_seconds=claim_lease,
        )
        if claimed is None:
            _report_unclaimed_delivery(self, ticket, using=using)
            return None
        hydrated_args, hydrated_kwargs = _hydrate_payload(claimed.payload)
        context = _ExecutionContext(claimed=claimed, using=using, segmented=True)
        if claim_lease < self.outbox_lease_seconds:
            # FAULT-4 (A2): restore the full lease before any work. Fenced on the
            # claim's own lease: a lost fence raises and no work runs.
            with tenant_database_unit(ticket.org_id, using=using):
                _fenced_heartbeat(context, extend_seconds=int(self.outbox_lease_seconds))
        token = _execution_context.set(context)
        authority_context = None
        authority_denial: AuthorityValidationDenied | OrganizationSuspendedError | None = None
        #: Same contract as the plain delivery path's flag: the BOUNDED
        #: disposition (re-arm below the ceiling, poison with its dead-letter
        #: snapshot at the ceiling), then re-raise after this unit commits.
        authority_binding_misbound: InvalidAuthorityBinding | None = None
        authority_reconciled = False
        request_pushed = False
        try:
            # D25 A10 (B2/S3): re-check active/suspended status right after
            # claim, before authority validation or run() -- claim-time
            # admission and the roster cache upstream are efficiency-only,
            # never the enforcement point.
            with tenant_database_unit(ticket.org_id, using=using):
                try:
                    require_active_organization(claimed.org_id)
                except OrganizationSuspendedError as exc:
                    _fenced_cancel(context, safe_error_code="tenant_suspended")
                    authority_denial = exc

            if authority_denial is not None:
                raise authority_denial

            self.push_request(
                args=tuple(hydrated_args),
                kwargs=hydrated_kwargs,
                retries=claimed.attempt_count,
                headers=headers,
                called_directly=False,
            )
            request_pushed = True

            with tenant_database_unit(ticket.org_id, using=using):
                try:
                    authority_context = validate_pre_effect_authority(
                        org_id=claimed.org_id,
                        principal=claimed.principal,
                        authority_ref=claimed.authority_ref,
                    )
                except AuthorityEffectAlreadySatisfied:
                    _fenced_complete(context)
                    authority_reconciled = True
                except AuthorityValidationDenied as exc:
                    _fenced_cancel(
                        context,
                        safe_error_code=_safe_error_code(exc, exc.reason_code),
                    )
                    _notify_authority_denial(
                        context,
                        reason_code=exc.reason_code,
                    )
                    authority_denial = exc
                except InvalidAuthorityBinding as exc:
                    # Same contract as the plain delivery path: this except
                    # attaches only to the claim validation above, so the
                    # finalize and poison alarms keep escaping. Bounded
                    # re-arm / poison-with-dead-letter INSIDE this unit
                    # (see _dispose_misbound_authority), flag set, and
                    # the raise AFTER the unit commits.
                    _dispose_misbound_authority(context, exc)
                    authority_binding_misbound = exc
                else:
                    require_post_effect_authority_finalizer(authority_context)

            # Raise AFTER the unit exits so the cite-stale commit survives
            # the raise and the alarm still escapes to the worker's retry
            # policy.
            if authority_binding_misbound is not None:
                raise authority_binding_misbound
            if authority_denial is not None:
                raise authority_denial
            if authority_reconciled:
                return None

            # The task body receives organization context for explicit
            # scoping, but no database transaction is kept open across
            # long-running work.
            set_current_organization_id(ticket.org_id)
            context.validated_authority = authority_context
            try:
                result = self.run(*hydrated_args, **hydrated_kwargs)
            except _OutboxRetrySignal as signal:
                return signal.disposition

            with tenant_database_unit(ticket.org_id, using=using):
                finalize_post_effect_authority(
                    authority_context,
                    outcome=AuthorityEffectOutcome.SUCCEEDED,
                )
                _fenced_complete(context)
            return result
        finally:
            if request_pushed:
                self.pop_request()
            clear_current_organization()
            _execution_context.reset(token)
