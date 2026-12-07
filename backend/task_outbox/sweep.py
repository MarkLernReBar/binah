"""Tenant-scoped lease recovery for durable task-outbox rows."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from uuid import UUID

from django.db import connections, transaction

from task_outbox.authority import (
    AuthorityEffectAlreadySatisfied,
    AuthorityValidationDenied,
    DeniedAuthorityWork,
    PoisonedTaskWork,
    notify_denied_authority_work,
    notify_poisoned_task_work,
    validate_pre_effect_authority,
)
from task_outbox.contracts import WorkStatus
from task_outbox.due_schedule import record_due_schedule_hint
from task_outbox.models import TaskOutbox, TaskOutboxDeadLetter
from task_outbox.tenant_units import announce_organization_bind

MAX_SWEEP_LIMIT = 1000
MAX_ATTEMPTS = 6
LEASE_EXPIRED = "lease_expired"


class RunningRowRecovery(str, Enum):
    """Outcome of recovering one lease-expired ``running`` row."""

    RETRIED = "retried"
    POISONED = "poisoned"


@dataclass(frozen=True)
class SweepResult:
    scanned: int = 0
    released_recovered: int = 0
    running_retried: int = 0
    poisoned: int = 0


def bind_scope_and_database_now(*, organization_id: UUID, using: str):
    """Fail closed on a conflicting transaction scope and return the DB clock.

    Shared by :func:`sweep_expired_work` and the single-row
    recovery path -- both need the identical "bind (or confirm) the RLS scope and
    read the database clock" preamble before locking a row.

    The raw ``set_config`` STAYS: ``tenancy.rls.bind_organization_session``
    no-ops when ``TENANT_RLS_ENABLED`` is off, and that flag defaults False, so
    routing the write through it would UNBIND this path in the default
    configuration. The bind is ANNOUNCED beside the write instead, so the
    tripwire can see it. Both callers invoke this inside their own
    ``transaction.atomic``, which the announcement requires.
    """

    connection = connections[using]
    with connection.cursor() as cursor:
        cursor.execute(
            """
            WITH existing_scope AS MATERIALIZED (
                SELECT NULLIF(current_setting('app.org_id', true), '') AS org_scope
            )
            SELECT CASE
                       WHEN existing_scope.org_scope IS NULL
                       THEN set_config('app.org_id', %s, true)
                       ELSE existing_scope.org_scope
                   END,
                   statement_timestamp()
              FROM existing_scope
             WHERE existing_scope.org_scope IS NULL
                OR existing_scope.org_scope = %s
            """,
            [str(organization_id), str(organization_id)],
        )
        row = cursor.fetchone()
    # ANNOUNCE WHAT THE STATEMENT RETURNED, NOT WHAT WAS REQUESTED. The WHERE
    # admits only a NULL or an EQUAL existing scope, so a CONFLICTING scope
    # returns ZERO ROWS and binds nothing: ``row`` is then None and NOTHING is
    # announced. ``row[0]`` is the scope the CASE produced -- the value
    # set_config just wrote, or the equal value it confirmed. Announcing
    # ``organization_id`` would claim a bind the GUC does not hold.
    if row is not None:
        announce_organization_bind(connection=connection, value=str(row[0]))
    return row


def _safe_snapshot(row: TaskOutbox, *, final_attempt_count: int) -> dict[str, object]:
    return {
        "outbox_ref": str(row.pk),
        "final_attempt_count": final_attempt_count,
        "final_status": WorkStatus.POISONED,
    }


def _safe_error_history(row: TaskOutbox, *, attempt: int, occurred_at) -> list[dict]:
    history: list[dict] = []
    if row.safe_error_code:
        history.append({"code": row.safe_error_code, "attempt": row.attempt_count})
    history.append(
        {
            "code": LEASE_EXPIRED,
            "attempt": attempt,
            "at": occurred_at.isoformat(),
        }
    )
    return history


def recover_released_row(row: TaskOutbox, *, using: str) -> None:
    """Reset one already-locked, lease-expired ``released`` row back to pending.

    The caller must already hold a row lock (e.g. ``select_for_update``) and
    have confirmed the lease has actually expired -- this function only
    mutates. Shared by :func:`sweep_expired_work`'s own loop and
    the single-row recovery path (factor, don't duplicate).
    """

    row.status = WorkStatus.PENDING
    row.released_at = None
    row.lease_expires_at = None
    row.save(
        using=using,
        update_fields=["status", "released_at", "lease_expires_at", "updated_at"],
    )


def recover_running_row(
    row: TaskOutbox,
    *,
    using: str,
    database_now: datetime,
) -> RunningRowRecovery:
    """Recover one already-locked, lease-expired ``running`` row.

    Re-arms to ``retry_pending`` (immediately due) below the attempt ceiling,
    or poisons and writes the one immutable dead letter at attempt 6 -- the
    same disposition :func:`task_outbox.celery._fenced_rearm` reaches for a
    live in-task retry, but usable here because the caller (this sweep's own
    loop, or a single-row recovery of an already-expired lease from
    outside a task) does not hold a currently-valid lease, which
    ``_fenced_rearm``'s fencing predicate requires.

    When the poisoned row has no ``authority_ref``, the handler registered for
    its task name (:func:`task_outbox.authority.register_poisoned_task_handler`)
    runs after the dead letter, in the caller's transaction on ``using``. An
    exception from that handler propagates: in :func:`sweep_expired_work` it
    rolls back the whole batch of the organization, and in the single-row path
    it leaves the SQS message on the DLQ for redelivery.
    """

    next_attempt = min(row.attempt_count + 1, MAX_ATTEMPTS)
    prior_error_history = _safe_error_history(row, attempt=next_attempt, occurred_at=database_now)
    row.attempt_count = next_attempt
    row.safe_error_code = LEASE_EXPIRED
    row.released_at = None
    row.started_at = None
    row.lease_expires_at = None

    if next_attempt < MAX_ATTEMPTS:
        row.status = WorkStatus.RETRY_PENDING
        row.available_at = database_now
        row.save(
            using=using,
            update_fields=[
                "status",
                "attempt_count",
                "safe_error_code",
                "available_at",
                "released_at",
                "started_at",
                "lease_expires_at",
                "updated_at",
            ],
        )
        # Nudge the 60s sweep (not the hourly backstop) for this immediately-due
        # retry. Fail-open: a lost hint just falls back to the backstop scan.
        record_due_schedule_hint(
            organization_id=row.organization_id,
            lane=row.lane,
            available_at=row.available_at,
        )
        return RunningRowRecovery.RETRIED

    row.status = WorkStatus.POISONED
    row.completed_at = database_now
    row.save(
        using=using,
        update_fields=[
            "status",
            "attempt_count",
            "safe_error_code",
            "released_at",
            "started_at",
            "lease_expires_at",
            "completed_at",
            "updated_at",
        ],
    )
    TaskOutboxDeadLetter.all_objects.using(using).get_or_create(
        organization_id=row.organization_id,
        source_outbox_id=row.pk,
        defaults={
            "safe_snapshot": _safe_snapshot(row, final_attempt_count=next_attempt),
            "error_history": prior_error_history,
            "poisoned_at": database_now,
        },
    )
    if row.authority_ref is None:
        # Inside the caller's atomic on ``using``: a raising handler rolls back
        # this poison and the dead letter, and with them the whole batch of the
        # caller (see :func:`task_outbox.authority.register_poisoned_task_handler`).
        notify_poisoned_task_work(
            PoisonedTaskWork(
                org_id=row.organization_id,
                outbox_ref=row.pk,
                task_name=row.task_name,
            )
        )
    return RunningRowRecovery.POISONED


def sweep_expired_work(
    *,
    organization_id: UUID,
    using: str,
    limit: int = 100,
) -> SweepResult:
    """Recover a bounded batch of expired released/running rows atomically.

    Rows are locked with ``SKIP LOCKED`` so concurrent sweepers split work.
    Every selection and mutation carries the owning organization and database;
    a pre-bound conflicting tenant scope returns no work.

    One atomic covers the whole batch. A poisoned-task handler that raises (see
    :func:`recover_running_row`) rolls back every recovery of this call, and the
    exception propagates. ``task_outbox.tasks.sweep_expired_registered_work``
    logs it, counts it as ``failed`` and continues with the next organization;
    the next tick sees the same expired rows again.
    """

    if not isinstance(using, str) or not using.strip():
        raise ValueError("using must name the owning organization database")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_SWEEP_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_SWEEP_LIMIT}")

    released_recovered = 0
    running_retried = 0
    poisoned = 0

    with transaction.atomic(using=using):
        scope = bind_scope_and_database_now(organization_id=organization_id, using=using)
        if scope is None:
            return SweepResult()
        bound_org, database_now = scope
        if bound_org != str(organization_id):
            return SweepResult()

        rows = list(
            TaskOutbox.all_objects.using(using)
            .select_for_update(skip_locked=True)
            .filter(
                organization_id=organization_id,
                status__in=(WorkStatus.RELEASED, WorkStatus.RUNNING),
                lease_expires_at__lte=database_now,
            )
            .order_by("lease_expires_at", "created_at", "id")[:limit]
        )

        for row in rows:
            try:
                validate_pre_effect_authority(
                    org_id=row.organization_id,
                    principal=row.principal,
                    authority_ref=row.authority_ref,
                )
            except AuthorityEffectAlreadySatisfied:
                row.status = WorkStatus.DONE
                row.safe_error_code = ""
                row.released_at = None
                row.started_at = None
                row.lease_expires_at = None
                row.completed_at = database_now
                row.save(
                    using=using,
                    update_fields=[
                        "status",
                        "safe_error_code",
                        "released_at",
                        "started_at",
                        "lease_expires_at",
                        "completed_at",
                        "updated_at",
                    ],
                )
                continue
            except AuthorityValidationDenied as exc:
                row.status = WorkStatus.CANCELLED
                row.safe_error_code = exc.reason_code
                row.released_at = None
                row.started_at = None
                row.lease_expires_at = None
                row.completed_at = database_now
                row.save(
                    using=using,
                    update_fields=[
                        "status",
                        "safe_error_code",
                        "released_at",
                        "started_at",
                        "lease_expires_at",
                        "completed_at",
                        "updated_at",
                    ],
                )
                if row.authority_ref is not None:
                    notify_denied_authority_work(
                        DeniedAuthorityWork(
                            org_id=row.organization_id,
                            outbox_ref=row.id,
                            task_name=row.task_name,
                            request_hash=row.request_hash,
                            authority_ref=row.authority_ref,
                            reason_code=exc.reason_code,
                        )
                    )
                continue
            if row.status == WorkStatus.RELEASED:
                recover_released_row(row, using=using)
                released_recovered += 1
                continue

            outcome = recover_running_row(row, using=using, database_now=database_now)
            if outcome is RunningRowRecovery.RETRIED:
                running_retried += 1
            else:
                poisoned += 1

    return SweepResult(
        scanned=len(rows),
        released_recovered=released_recovered,
        running_retried=running_retried,
        poisoned=poisoned,
    )
