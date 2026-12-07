"""Atomic worker claim for durable task-outbox rows."""

from __future__ import annotations

import contextlib
import json
import logging
import time
from typing import Any, Mapping
from uuid import UUID

from django.conf import settings
from django.db import InterfaceError, OperationalError, connections, transaction

from task_outbox.contracts import (
    OUTBOX_CLOCK_SKEW_ALLOWANCE_SECONDS,
    ClaimedWork,
    WorkStatus,
)
from task_outbox.models import TaskOutbox
from task_outbox.tenant_units import announce_organization_bind

logger = logging.getLogger(__name__)

#: Platform defaults for the connect retry that runs BEFORE the claim statement.
#: Round 9 lost five research tickets when a worker could not open a database
#: connection ("Can't assign requested address") inside ``claim_work``: the
#: delivery raised, the ticket stayed RELEASED, and only the expired-lease sweep
#: (60-90 s at best, the full lease at worst) returned it. A connect failure
#: happens before any statement is sent, so retrying it cannot claim twice.
#: Override per deployment with the Django settings of the same name.
DEFAULT_CLAIM_CONNECT_ATTEMPTS = 4
DEFAULT_CLAIM_CONNECT_BACKOFF_SECONDS = 0.5
DEFAULT_CLAIM_CONNECT_MAX_BACKOFF_SECONDS = 4.0

#: Seam for tests; production sleeps for real.
_sleep = time.sleep


def claim_connect_policy() -> tuple[int, float, float]:
    """(attempts, first backoff seconds, max backoff seconds) from settings, bounded."""

    attempts = getattr(settings, "TASK_OUTBOX_CLAIM_CONNECT_ATTEMPTS", DEFAULT_CLAIM_CONNECT_ATTEMPTS)
    backoff = getattr(
        settings,
        "TASK_OUTBOX_CLAIM_CONNECT_BACKOFF_SECONDS",
        DEFAULT_CLAIM_CONNECT_BACKOFF_SECONDS,
    )
    ceiling = getattr(
        settings,
        "TASK_OUTBOX_CLAIM_CONNECT_MAX_BACKOFF_SECONDS",
        DEFAULT_CLAIM_CONNECT_MAX_BACKOFF_SECONDS,
    )
    try:
        attempts = max(1, min(10, int(attempts)))
    except (TypeError, ValueError):
        attempts = DEFAULT_CLAIM_CONNECT_ATTEMPTS
    try:
        backoff = max(0.0, min(30.0, float(backoff)))
    except (TypeError, ValueError):
        backoff = DEFAULT_CLAIM_CONNECT_BACKOFF_SECONDS
    try:
        ceiling = max(backoff, min(60.0, float(ceiling)))
    except (TypeError, ValueError):
        ceiling = max(backoff, DEFAULT_CLAIM_CONNECT_MAX_BACKOFF_SECONDS)
    return attempts, backoff, ceiling


def ensure_claim_connection(connection: Any) -> int:
    """Open ``connection`` before the claim, retrying a transient connect failure.

    Only the CONNECT is retried. It runs before any statement, so a retry can
    never claim the row twice. A failure of the claim statement itself is not
    retried here: the UPDATE may have committed, and the expired-lease sweep owns
    that case. Inside an open atomic block the connection is the caller's, so it
    is neither closed nor retried. Returns the number of attempts used; raises
    the last connect error when every attempt fails.
    """

    if getattr(connection, "in_atomic_block", False):
        connection.ensure_connection()
        return 1
    attempts, backoff, ceiling = claim_connect_policy()
    delay = backoff
    for attempt in range(1, attempts + 1):
        try:
            connection.ensure_connection()
            return attempt
        except (OperationalError, InterfaceError) as exc:
            if attempt >= attempts:
                logger.error(
                    "task outbox claim could not open a database connection",
                    extra={"attempts": attempt, "exception_class": type(exc).__name__},
                )
                raise
            logger.warning(
                "task outbox claim connect failed; retrying",
                extra={"attempt": attempt, "exception_class": type(exc).__name__},
            )
            try:
                # Drop the half-open handle so the next attempt connects fresh.
                connection.close()
            except Exception as close_exc:  # noqa: BLE001 - closing a broken handle may itself fail
                logger.debug(
                    "task outbox claim could not close the failed connection",
                    extra={"attempt": attempt, "exception_class": type(close_exc).__name__},
                )
            _sleep(delay)
            delay = min(ceiling, delay * 2 if delay else 0.0)
    return attempts  # pragma: no cover - the loop returns or raises


def _returned_mapping(value: object, *, field: str) -> Mapping[str, Any]:
    """Normalize JSON returned by drivers that do not register a JSON decoder."""

    if isinstance(value, bytes):
        value = value.decode("utf-8")
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise TypeError(f"claimed {field} must be a JSON object")
    return value


def _returned_optional_mapping(value: object, *, field: str) -> Mapping[str, Any] | None:
    if value is None:
        return None
    return _returned_mapping(value, field=field)


#: Binds ``app.org_id`` transaction-locally when no scope is bound, confirms an
#: EQUAL bound scope, and returns NO ROW for a CONFLICTING one. It reads no
#: table, so no row-level-security policy is evaluated while it runs: the bind is
#: complete before the claim or release statement that depends on it starts.
BIND_OR_CONFIRM_ORG_SCOPE_SQL = """
    SELECT CASE
               WHEN existing_scope.org_scope IS NULL
               THEN set_config('app.org_id', %s, true)
               ELSE existing_scope.org_scope
           END AS org_scope
      FROM (
            SELECT NULLIF(current_setting('app.org_id', true), '') AS org_scope
      ) AS existing_scope
     WHERE existing_scope.org_scope IS NULL
        OR existing_scope.org_scope = %s
"""


class _NothingMatched(Exception):
    """Rolls back the bind savepoint when the scoped statement matched no row."""


def bind_or_confirm_org_scope(connection: Any, organization_id: UUID) -> str | None:
    """Bind or confirm ``app.org_id`` in its OWN statement; return the bound scope.

    WHY A SEPARATE STATEMENT. The claim and the interactive release used to bind
    inside their own UPDATE's ``MATERIALIZED`` CTE and relied on Postgres running
    that CTE before the row's FORCE RLS policy read ``app.org_id``. Postgres does
    not promise that order: PostgreSQL 15.20 and 17.12 evaluate the policy qual
    first, read an empty scope, hide the row, and the CTE never runs, so the
    claim matched zero rows for a role that does not bypass RLS (15.19 and 17.11
    happened to run the CTE first). A bind that completes in an earlier statement
    does not depend on the planner.

    Returns ``None`` when a DIFFERENT organization is already bound: nothing is
    written, and the caller must treat that as a miss. A raw ``set_config``, not
    ``bind_organization_session``, which no-ops while ``TENANT_RLS_ENABLED`` is off
    (see ``tenancy.rls.announce_organization_bind``).
    """

    with connection.cursor() as cursor:
        cursor.execute(
            BIND_OR_CONFIRM_ORG_SCOPE_SQL,
            [str(organization_id), str(organization_id)],
        )
        row = cursor.fetchone()
    if row is None or not row[0]:
        return None
    return str(row[0])


def _execute_claim(connection, statement: str, lease_seconds: int, outbox_ref, organization_id, task_name: str):
    """Run the claim UPDATE and return its one row, or ``None``."""

    with connection.cursor() as cursor:
        cursor.execute(
            statement,
            (
                WorkStatus.RUNNING,
                lease_seconds,
                outbox_ref,
                organization_id,
                task_name,
                WorkStatus.RELEASED,
                # The SAME allowance `release_interactive` applied: it admits a
                # row whose application-stamped `available_at` leads the
                # database clock, and this claim would otherwise refuse the very
                # work it just released. See
                # OUTBOX_CLOCK_SKEW_ALLOWANCE_SECONDS.
                OUTBOX_CLOCK_SKEW_ALLOWANCE_SECONDS,
            ),
        )
        row = cursor.fetchone()
    return row


def _bound_claim(connection, *, using: str, statement: str, organization_id, lease_seconds: int, outbox_ref, task_name: str):
    """Bind, announce, then claim, inside one savepoint; ``None`` leaves no bind.

    The bind is announced BEFORE the UPDATE, so the org-read tripwire sees a live
    bind when the claim statement runs (the UPDATE no longer carries the
    ``set_config`` its self-bind exemption matches). A zero-row claim raises inside
    the savepoint, which rolls back the GUC and the record entry made in it, so
    ZERO ROWS STILL MEANS NO BIND: an unbound caller is left unbound, and an equal
    pre-bound caller keeps its own outer entry.
    """

    try:
        with transaction.atomic(using=using):
            scope = bind_or_confirm_org_scope(connection, organization_id)
            if scope is None:
                # A CONFLICTING scope is bound. Nothing was written, so announce
                # nothing: a record for the REQUESTED organization would report a
                # wrong-tenant read as bound.
                return None
            announce_organization_bind(connection=connection, value=scope)
            row = _execute_claim(connection, statement, lease_seconds, outbox_ref, organization_id, task_name)
            if row is None:
                raise _NothingMatched
            return row
    except _NothingMatched:
        return None


def claim_work(
    *,
    organization_id: UUID,
    outbox_ref: UUID,
    task_name: str,
    using: str,
    lease_seconds: int,
) -> ClaimedWork | None:
    """Claim one exact released ticket and hydrate its work in one UPDATE.

    Ticket fields are matched independently so a forged or stale ticket cannot
    claim another organization's row, another task, future work, or work no
    longer owned by the broker. The payload never comes from the ticket.
    """

    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int):
        raise ValueError("lease_seconds must be positive")
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")
    if not isinstance(using, str) or not using.strip():
        raise ValueError("using must name the owning organization database")

    connection = connections[using]
    ensure_claim_connection(connection)
    table = connection.ops.quote_name(TaskOutbox._meta.db_table)
    returned_columns = (
        "id",
        "organization_id",
        "task_name",
        "lane",
        "payload",
        "principal",
        "authority_ref",
        "request_hash",
        "attempt_count",
        "lease_expires_at",
        "started_at",
    )
    quoted_returning = ", ".join(connection.ops.quote_name(name) for name in returned_columns)

    # The scope is bound BEFORE this statement (``bind_or_confirm_org_scope``), so
    # the CTE only READS it; the row policy and the confirm predicate below both
    # see the bound value whatever order the planner evaluates them in.
    statement = f"""
        WITH claim_scope AS MATERIALIZED (
            SELECT
                NULLIF(current_setting('app.org_id', true), '') AS org_scope,
                statement_timestamp() AS claimed_at
        )
        UPDATE {table} AS claimed_row
           SET {connection.ops.quote_name('status')} = %s,
               {connection.ops.quote_name('lease_expires_at')} =
                   (SELECT claimed_at FROM claim_scope) + make_interval(secs => %s),
               {connection.ops.quote_name('started_at')} =
                   (SELECT claimed_at FROM claim_scope),
               {connection.ops.quote_name('updated_at')} =
                   (SELECT claimed_at FROM claim_scope)
         WHERE claimed_row.{connection.ops.quote_name('organization_id')}::text =
                   (SELECT org_scope FROM claim_scope)
           AND claimed_row.{connection.ops.quote_name('id')} = %s
           AND claimed_row.{connection.ops.quote_name('organization_id')} = %s
           AND claimed_row.{connection.ops.quote_name('task_name')} = %s
           AND claimed_row.{connection.ops.quote_name('status')} = %s
           AND claimed_row.{connection.ops.quote_name('available_at')}
               <= (SELECT claimed_at FROM claim_scope)
                  + make_interval(secs => %s)
        RETURNING {quoted_returning}
    """

    with contextlib.ExitStack() as claim_unit:
        if not connection.in_atomic_block:
            # R19 DEFECT 2: THE PRODUCTION CALLERS RUN THIS OUTSIDE ANY ATOMIC. The claim runs in its
            # OWN short atomic, so the bind below is live while the claim statement runs. That atomic
            # commits when the claim returns, exactly as autocommit did, so the row stays RUNNING when
            # the caller's later atomic rolls back (``approval_scheduling/tasks.py`` relies on that).
            # Reads AFTER this function returns are still outside any atomic and still unbound
            # (``test_arm6``).
            claim_unit.enter_context(transaction.atomic(using=using))
        row = _bound_claim(
            connection,
            using=using,
            statement=statement,
            organization_id=organization_id,
            lease_seconds=lease_seconds,
            outbox_ref=outbox_ref,
            task_name=task_name,
        )

    if row is None:
        # ZERO ROWS MEANS NO BIND. A CONFLICTING scope wrote nothing, and a
        # zero-row claim rolled its bind back with its savepoint. Announce NOTHING.
        return None

    values = dict(zip(returned_columns, row))
    # ANNOUNCE AGAIN AT THE ENCLOSING LEVEL. The announcement made inside the
    # bind savepoint reads NOT LIVE once that savepoint is released
    # (``organization_bind_is_live`` requires every recorded savepoint to be
    # open), so an in-atomic caller would otherwise lose its record. The returned
    # ``organization_id`` IS the bound scope: the UPDATE confirms
    # ``organization_id::text = current_setting('app.org_id')``.
    #
    # In production ``claim_work`` runs OUTSIDE any atomic (``celery.py``), so this
    # call runs after the claim's own unit committed: Django runs the on-commit
    # sentinel immediately, no ``run_on_commit`` entry exists, and the record reads
    # not live, which is correct because the transaction-local bind is gone. THE
    # CALL IS RETAINED DELIBERATELY: it is what keeps the record live for a caller
    # INSIDE an atomic, and ``tenancy/tests/test_task_substrate_bind_experiment.py``
    # arms 5 and 6 pin both shapes.
    announce_organization_bind(
        connection=connection, value=str(values["organization_id"])
    )
    return ClaimedWork(
        outbox_ref=values["id"],
        org_id=values["organization_id"],
        task_name=values["task_name"],
        lane=values["lane"],
        payload=_returned_mapping(values["payload"], field="payload"),
        principal=_returned_mapping(values["principal"], field="principal"),
        authority_ref=_returned_optional_mapping(
            values["authority_ref"],
            field="authority_ref",
        ),
        request_hash=values["request_hash"],
        attempt_count=values["attempt_count"],
        lease_expires_at=values["lease_expires_at"],
        started_at=values["started_at"],
    )
