"""Capacity-bounded durable release for task-outbox lanes."""

from __future__ import annotations

import logging

from django.db import connections, transaction
from django.utils import timezone

from task_outbox.authority import (
    AuthorityEffectAlreadySatisfied,
    AuthorityValidationDenied,
    DeniedAuthorityWork,
    InvalidAuthorityBinding,
    notify_denied_authority_work,
    validate_pre_effect_authority,
)
from task_outbox.contracts import SlimTicket, WorkLane, WorkStatus
from task_outbox.models import TaskOutbox, TaskOutboxDeadLetter
from task_outbox.tenant_units import announce_organization_bind

logger = logging.getLogger(__name__)


def _positive_integer(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field} must be a positive integer")
    return value


def _cancel_denied_releases(
    *,
    rows: list[tuple[str, object, object]],
    using: str,
) -> list[tuple[str, object, object]]:
    """Keep authority-denied rows from becoming publishable tickets."""

    allowed: list[tuple[str, object, object]] = []
    for task_name, organization_id, outbox_ref in rows:
        work = TaskOutbox.all_objects.using(using).get(
            id=outbox_ref,
            organization_id=organization_id,
            status=WorkStatus.RELEASED,
        )
        try:
            validate_pre_effect_authority(
                org_id=work.organization_id,
                principal=work.principal,
                authority_ref=work.authority_ref,
            )
        except AuthorityEffectAlreadySatisfied:
            completed_at = timezone.now()
            updated = (
                TaskOutbox.all_objects.using(using)
                .filter(
                    id=work.id,
                    organization_id=work.organization_id,
                    status=WorkStatus.RELEASED,
                )
                .update(
                    status=WorkStatus.DONE,
                    safe_error_code="",
                    released_at=None,
                    lease_expires_at=None,
                    completed_at=completed_at,
                )
            )
            if updated != 1:
                raise RuntimeError("reconciled outbox release lost its transaction fence")
            continue
        except AuthorityValidationDenied as exc:
            cancelled_at = timezone.now()
            updated = (
                TaskOutbox.all_objects.using(using)
                .filter(
                    id=work.id,
                    organization_id=work.organization_id,
                    status=WorkStatus.RELEASED,
                )
                .update(
                    status=WorkStatus.CANCELLED,
                    safe_error_code=exc.reason_code,
                    released_at=None,
                    lease_expires_at=None,
                    completed_at=cancelled_at,
                )
            )
            if updated != 1:
                raise RuntimeError("authority-denied outbox release lost its transaction fence")
            if work.authority_ref is not None:
                notify_denied_authority_work(
                    DeniedAuthorityWork(
                        org_id=work.organization_id,
                        outbox_ref=work.id,
                        task_name=work.task_name,
                        request_hash=work.request_hash,
                        authority_ref=work.authority_ref,
                        reason_code=exc.reason_code,
                    )
                )
            continue
        except InvalidAuthorityBinding as exc:
            # BOUNDED DISPOSITION, THE WORKER'S OWN RULE. A misbound row used to
            # re-raise here, roll back the whole lane batch for this
            # organization, and return to pending without spending an attempt,
            # so it looped on every drain tick and blocked its healthy
            # siblings. It now goes through the same bounded rule that
            # ``task_outbox.celery._fenced_rearm_write`` applies to a claimed
            # misbound row: retry_pending with attempt + 1 below MAX_ATTEMPTS,
            # poisoned with its dead-letter snapshot at the ceiling. No worker
            # can hold this row: this transaction set it to released and has
            # not published it. No poison notify fires (see
            # ``_fenced_rearm_write`` for why). The ERROR log stays the alarm.
            from task_outbox.celery import (
                DEFAULT_RETRY_DELAY_SECONDS,
                MAX_ATTEMPTS,
                MISBOUND_AUTHORITY_SAFE_ERROR_CODE,
            )

            logger.error(
                "task-outbox release could not revalidate a released row's "
                "authority: outbox_ref=%s organization_id=%s task_name=%s "
                "error=%s: %s. The row is re-armed below the attempt ceiling "
                "or poisoned with its dead-letter snapshot at the ceiling; "
                "the rest of the batch is released.",
                outbox_ref,
                organization_id,
                task_name,
                type(exc).__name__,
                exc,
                exc_info=True,
            )
            connection = connections[using]
            table = connection.ops.quote_name(TaskOutbox._meta.db_table)
            q = connection.ops.quote_name
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    WITH disposal_clock AS MATERIALIZED (
                        SELECT statement_timestamp() AS disposed_at
                    )
                    UPDATE {table} AS work
                       SET {q('status')} = CASE
                               WHEN work.{q('attempt_count')} + 1 >= %s THEN %s ELSE %s END,
                           {q('attempt_count')} = work.{q('attempt_count')} + 1,
                           {q('available_at')} = CASE
                               WHEN work.{q('attempt_count')} + 1 >= %s
                                   THEN work.{q('available_at')}
                               ELSE clock.disposed_at + make_interval(secs => %s) END,
                           {q('safe_error_code')} = %s,
                           {q('released_at')} = NULL,
                           {q('started_at')} = NULL,
                           {q('lease_expires_at')} = NULL,
                           {q('completed_at')} = CASE
                               WHEN work.{q('attempt_count')} + 1 >= %s THEN clock.disposed_at
                               ELSE NULL END,
                           {q('updated_at')} = clock.disposed_at
                      FROM disposal_clock AS clock
                     WHERE work.{q('id')} = %s
                       AND work.{q('organization_id')} = %s
                       AND work.{q('status')} = %s
                       AND work.{q('attempt_count')} = %s
                    RETURNING work.{q('status')}, clock.disposed_at
                    """,
                    [
                        MAX_ATTEMPTS,
                        WorkStatus.POISONED,
                        WorkStatus.RETRY_PENDING,
                        MAX_ATTEMPTS,
                        DEFAULT_RETRY_DELAY_SECONDS,
                        MISBOUND_AUTHORITY_SAFE_ERROR_CODE,
                        MAX_ATTEMPTS,
                        work.id,
                        work.organization_id,
                        WorkStatus.RELEASED,
                        work.attempt_count,
                    ],
                )
                disposed = cursor.fetchone()
            if disposed is None:
                raise RuntimeError("misbound outbox release lost its transaction fence")
            status, disposed_at = disposed
            if status == WorkStatus.POISONED:
                TaskOutboxDeadLetter.objects.using(using).get_or_create(
                    organization_id=work.organization_id,
                    source_outbox_id=work.id,
                    defaults={
                        "safe_snapshot": {
                            "outbox_ref": str(work.id),
                            "final_attempt_count": MAX_ATTEMPTS,
                            "final_status": WorkStatus.POISONED,
                        },
                        "error_history": [
                            {
                                "code": MISBOUND_AUTHORITY_SAFE_ERROR_CODE,
                                "attempt": MAX_ATTEMPTS,
                                "at": disposed_at.isoformat(),
                            }
                        ],
                        "poisoned_at": disposed_at,
                    },
                )
            continue
        allowed.append((task_name, organization_id, outbox_ref))
    return allowed


def release_due(
    *,
    organization,
    lane: WorkLane | str,
    capacity_k: int,
    limit: int,
    using: str,
    allowed_task_names: frozenset[str] | set[str],
    release_lease_seconds: int = 60,
) -> list[SlimTicket]:
    """Move due durable rows into ``released`` without publishing them.

    A transaction-scoped advisory mutex serializes only one organization/lane
    capacity calculation. It is not leader election: there is no elected
    process, renewable ownership, or work performed outside this transaction.
    Hash collisions can only serialize unrelated drains, never weaken K.

    ``organization`` is read for its IDENTITY ONLY: every SQL parameter below
    binds on ``str(organization.pk)``, never on the instance itself, and no
    statement in this function names ``users_organization``
    (``test_release_statement_never_reads_or_locks_organization_row``,
    ``test_release_does_not_lock_organization_row``).

    D22 DR1 row
    ``dr1_task_outbox_tenant_bind_reads_a_pinned_model_on_the_tenant_alias``:
    this function used to ALSO require ``organization._state.db in (None,
    using)`` — i.e. that the instance had already been (re-)loaded FROM
    ``using`` — before it would touch anything. That requirement forced every
    caller to first re-read the PINNED ``users.Organization`` ON the tenant
    alias (:func:`task_outbox.tenant_bind.load_organization_on_alias`) purely
    to obtain an instance this function would accept, even though nothing
    below ever dereferences it beyond ``.pk``. Because ``users`` is pinned,
    that re-read fails closed for every dedicated tenant until
    ``PINNED_ORGANIZATION_COLOCATION_ROUTE`` (route (a)) is provisioned out of
    band — so the requirement made release_due depend on infrastructure it
    never actually needed. It is DROPPED rather than satisfied: pass any
    already-loaded ``organization`` instance, on ANY alias, including one that
    was never loaded on ``using`` at all. Residency (which alias is correct
    for this tenant) is decided once by
    :func:`tenancy.connection_manager.tenant_db_binding_from_routing`; it is
    the caller's business, never this function's.
    """

    if not isinstance(using, str) or not using.strip():
        raise ValueError("using must name the owning organization database")
    try:
        normalized_lane = WorkLane(lane)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"unsupported work lane: {lane!r}") from exc
    if normalized_lane == WorkLane.INTERACTIVE:
        raise ValueError("interactive lane is not released by durable drainers")
    capacity_k = _positive_integer(capacity_k, field="capacity_k")
    limit = _positive_integer(limit, field="limit")
    release_lease_seconds = _positive_integer(
        release_lease_seconds,
        field="release_lease_seconds",
    )
    if not isinstance(allowed_task_names, (frozenset, set)) or not allowed_task_names:
        raise ValueError("allowed_task_names must be a nonempty set")
    if any(not isinstance(name, str) or not name.strip() for name in allowed_task_names):
        raise ValueError("allowed_task_names must contain only nonblank task names")
    if organization.pk is None or organization._state.adding:
        raise ValueError("organization must already exist")

    connection = connections[using]
    if connection.vendor != "postgresql":
        raise RuntimeError("release_due requires PostgreSQL")
    table = connection.ops.quote_name(TaskOutbox._meta.db_table)
    q = connection.ops.quote_name

    acquire_mutex = """
        WITH release_scope AS MATERIALIZED (
            SELECT
                CASE
                    WHEN existing_scope.org_scope IS NULL
                    THEN set_config('app.org_id', %s, true)
                    ELSE existing_scope.org_scope
                END AS org_scope
              FROM (
                    SELECT NULLIF(current_setting('app.org_id', true), '') AS org_scope
              ) AS existing_scope
             WHERE existing_scope.org_scope IS NULL
                OR existing_scope.org_scope = %s
        )
        SELECT pg_advisory_xact_lock(
                   hashtextextended(
                       'task-outbox-release:' || scope.org_scope || ':' || %s,
                       0
                   )
               ),
               scope.org_scope
          FROM release_scope AS scope
    """

    release_statement = f"""
        WITH release_scope AS MATERIALIZED (
            SELECT existing_scope.org_scope,
                   statement_timestamp() AS released_at
              FROM (
                    SELECT NULLIF(current_setting('app.org_id', true), '') AS org_scope
              ) AS existing_scope
             WHERE existing_scope.org_scope = %s
        ),
        release_budget AS MATERIALIZED (
            SELECT
                scope.org_scope,
                scope.released_at,
                GREATEST(%s - COUNT(in_flight.{q('id')}), 0)::integer AS slots
              FROM release_scope AS scope
              LEFT JOIN {table} AS in_flight
                ON in_flight.{q('organization_id')}::text = scope.org_scope
               AND in_flight.{q('lane')} = %s
               AND in_flight.{q('status')} IN (%s, %s)
             GROUP BY scope.org_scope, scope.released_at
        ),
        release_candidates AS MATERIALIZED (
            SELECT
                candidate.{q('id')},
                candidate.{q('outbox_priority')},
                candidate.{q('available_at')},
                candidate.{q('created_at')}
              FROM {table} AS candidate
              CROSS JOIN release_budget AS budget
             WHERE candidate.{q('organization_id')}::text = budget.org_scope
               AND candidate.{q('lane')} = %s
               AND candidate.{q('status')} IN (%s, %s)
               AND candidate.{q('task_name')} = ANY(%s)
               AND candidate.{q('available_at')} <= budget.released_at
             ORDER BY
                candidate.{q('outbox_priority')} DESC,
                candidate.{q('available_at')} ASC,
                candidate.{q('created_at')} ASC,
                candidate.{q('id')} ASC
             LIMIT (SELECT LEAST(slots, %s) FROM release_budget)
             FOR UPDATE OF candidate SKIP LOCKED
        ),
        released_rows AS (
            UPDATE {table} AS released
               SET {q('status')} = %s,
                   {q('released_at')} = budget.released_at,
                   {q('lease_expires_at')} =
                       budget.released_at + make_interval(secs => %s),
                   {q('updated_at')} = budget.released_at
              FROM release_candidates AS candidate
              CROSS JOIN release_budget AS budget
             WHERE released.{q('id')} = candidate.{q('id')}
            RETURNING
                released.{q('id')},
                released.{q('organization_id')},
                released.{q('task_name')}
        )
        SELECT released.{q('task_name')},
               released.{q('organization_id')},
               released.{q('id')}
          FROM released_rows AS released
          JOIN release_candidates AS candidate ON candidate.{q('id')} = released.{q('id')}
         ORDER BY
            candidate.{q('outbox_priority')} DESC,
            candidate.{q('available_at')} ASC,
            candidate.{q('created_at')} ASC,
            candidate.{q('id')} ASC
    """

    mutex_parameters = (
        str(organization.pk),
        str(organization.pk),
        normalized_lane.value,
    )
    release_parameters = (
        str(organization.pk),
        capacity_k,
        normalized_lane.value,
        WorkStatus.RELEASED,
        WorkStatus.RUNNING,
        normalized_lane.value,
        WorkStatus.PENDING,
        WorkStatus.RETRY_PENDING,
        sorted(allowed_task_names),
        limit,
        WorkStatus.RELEASED,
        release_lease_seconds,
    )

    with transaction.atomic(using=using):
        with connection.cursor() as cursor:
            # Advisory locking and the capacity read must be separate commands.
            # Under READ COMMITTED, a command snapshot is taken before a waiting
            # advisory lock is acquired; combining them lets concurrent waiters
            # retain a stale in-flight count and over-release K.
            cursor.execute(acquire_mutex, mutex_parameters)
            mutex_row = cursor.fetchone()
            if mutex_row is None:
                # ZERO ROWS MEANS NO BIND. The CTE admits only a NULL or an EQUAL
                # existing scope, so a CONFLICTING scope leaves it empty, its
                # set_config never runs, and the caller releases nothing.
                # Announce NOTHING: the GUC holds the other organization.
                return []
            # ANNOUNCE THE SCOPE THE STATEMENT RETURNED. The mutex statement
            # selects ``scope.org_scope`` as its second column, so that column IS
            # the scope the CTE produced -- the value set_config wrote, or the
            # equal value it confirmed. The raw set_config STAYS:
            # bind_organization_session no-ops when TENANT_RLS_ENABLED is off,
            # which is the default.
            announce_organization_bind(connection=connection, value=str(mutex_row[1]))
            cursor.execute(release_statement, release_parameters)
            rows = cursor.fetchall()
        rows = _cancel_denied_releases(rows=rows, using=using)

    return [
        SlimTicket(task_name=task_name, org_id=organization_id, outbox_ref=outbox_ref)
        for task_name, organization_id, outbox_ref in rows
    ]
