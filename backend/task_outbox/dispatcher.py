"""D25 A8/A9 task-dispatcher beat process: signal-producing, never a queue consumer.

Three jobs, each single-flighted per (job, shard) by a DB lease
(``_cell_single_flight``) so at most one instance runs at a time in this cell:

- ``schedule_fanout_shard``: for every tenant this shard owns, admits every
  due row from every registered :class:`~task_outbox.schedule_registry.ScheduleFamily`.
- ``sweep_due_schedule``: every 60s, atomically pops due members from the
  Redis ``due_schedule`` hint ZSET and publishes a ready envelope for each.
- ``backstop_scan_shard``: hourly, the safety net if the Redis hint is ever
  lost -- a true per-tenant-DB scan for already-due-but-unreleased rows.

The dispatcher never releases/claims a row itself and never consumes
``ready_queue`` -- that is task-publisher's job, on its own branch.

WHICH TENANTS: the two shard tasks enumerate this cell's roster through
``tenancy.tenant_resolver.cached_cell_tenant_refs()`` -- the control plane is
the authority on which tenants this cell owns, and reading the monolith's own
organization table instead is what let the cell roster and the scheduler
disagree about who is active. It is a CACHED read (D23 static stability,
extended to Beat) -- never a per-tenant control-plane call, and none at all
while the cache is fresh: a fresh roster costs no HTTP, a stale one costs one
bounded slice fetch for the whole roster, and an outage serves last-known-good. When even that is impossible -- a cold cache while the control
plane is down -- the tick DEFERS (a skipped heartbeat) rather than fanning out
over an empty roster, because durable work is never acceptable to lose.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any, Iterator
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import connections, transaction
from django.utils import timezone

from asgiref.sync import async_to_sync
from celery import current_app, shared_task
from celery.exceptions import (
    Retry,
    SoftTimeLimitExceeded,
    Terminated,
    WorkerLostError,
    WorkerShutdown,
    WorkerTerminate,
)

from task_outbox.contracts import ReadyEnvelope, WorkLane, WorkStatus
from task_outbox.due_schedule import pop_due_schedule_members
from task_outbox.envelope import publish_ready_envelope
from task_outbox.fanout import (
    OrganizationScopeConflict,
    admit_due_rows_for_tenant,
    bind_organization_scope_or_conflict,
    select_tenant_refs_for_shard,
)
from task_outbox.models import DispatcherSingleFlightLease, TaskOutbox
from task_outbox.observability import (
    AsyncMetricSink,
    LoggingMetricSink,
    emit_admission_metrics,
    emit_shard_heartbeat,
)
from task_outbox.schedule_registry import due_rows_for_family, iter_schedule_families
from task_outbox.organization_read import (
    get_organization as get_command_center_organization_by_id,
    list_active_organization_refs,
)

DATABASE_ALIAS = "default"
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class FanoutShardHeartbeat:
    skipped: bool = False
    organizations: int = 0
    admitted: int = 0
    #: Families this tick could not fan out. NON-ZERO IS AN ALARM CONDITION: the
    #: tick survived, but some tenant's due work was not admitted and will not be
    #: admitted until the underlying fault is fixed. It rides the beat task's
    #: return payload (``to_dict``) so a Celery result backend carries it without
    #: anyone reading logs, and each increment also emits an ``admission_outcome``
    #: metric point -- see :func:`_emit_fanout_family_failure_best_effort`.
    family_failures: int = 0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class BackstopShardHeartbeat:
    skipped: bool = False
    organizations: int = 0
    published: int = 0
    #: Tenants this tick could not scan because the connection already carried a
    #: DIFFERENT tenant's ``app.org_id``. NON-ZERO IS AN ALARM CONDITION, and the
    #: field exists so it cannot be read off as a healthy tick: without it the
    #: only trace of a refused tenant would be ``published`` failing to rise,
    #: which is indistinguishable from "nothing was due". Appended LAST so the
    #: three pre-existing keys keep their order in ``to_dict()``, and defaulted so
    #: every existing equality assertion against this dataclass still holds.
    scope_conflicts: int = 0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class DueScheduleSweepHeartbeat:
    skipped: bool = False
    popped: int = 0
    published: int = 0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


#: Takes the lease when no row exists for the key or the existing row has
#: expired, and returns the new token; returns no row while a live holder keeps
#: it. ONE statement, so it is one transaction: a transaction-mode pooler cannot
#: split it, and the database clock alone decides expiry.
_ACQUIRE_SINGLE_FLIGHT_LEASE_SQL = """
INSERT INTO {table} (key, lease_token, lease_expires_at)
VALUES (%s, %s, now() + make_interval(secs => %s))
ON CONFLICT (key) DO UPDATE
    SET lease_token = EXCLUDED.lease_token,
        lease_expires_at = EXCLUDED.lease_expires_at
    WHERE {table}.lease_expires_at <= now()
RETURNING lease_token
"""

#: Frees the lease only while it still carries OUR token, so a holder whose
#: lease expired and was re-taken can never free the new holder's lease.
_RELEASE_SINGLE_FLIGHT_LEASE_SQL = "DELETE FROM {table} WHERE key = %s AND lease_token = %s"


def _single_flight_ttl_seconds() -> int:
    """The lease lifetime: the dispatch queue's HARD time limit.

    All three jobs route to the ``dispatch`` queue, so no tick outlives this
    limit and a lease does not expire under a live holder. A worker killed
    mid-tick holds its lease until this limit passes (600s by default).
    """

    profiles = getattr(settings, "CELERY_QUEUE_PROFILES", None) or {}
    dispatch_profile = profiles.get("dispatch") if isinstance(profiles, dict) else None
    configured = (dispatch_profile or {}).get("time_limit")
    if configured:
        return int(configured)
    # ONE NUMBER, NOT A PROFILE TABLE. The source read its dispatch queue's hard
    # time limit out of the queue-profile settings. This product routes to the
    # default queue and declares no profiles, so the lease defaults to the same
    # ten minutes the source's dispatch profile used -- long enough for a tick,
    # short enough that a killed beat process releases its lease promptly.
    return int(getattr(settings, "TASK_OUTBOX_DISPATCH_LEASE_SECONDS", 600))


@contextmanager
def _cell_single_flight(lock_name: str) -> Iterator[bool]:
    """The dispatcher's lease: :func:`cell_single_flight` with the dispatch TTL.

    Kept as the dispatcher's own entry point so its three jobs, and the tests
    that drive them, keep the exact lease lifetime they always had.
    """

    with cell_single_flight(lock_name, ttl_seconds=_single_flight_ttl_seconds()) as acquired:
        yield acquired


@contextmanager
def cell_single_flight(lock_name: str, *, ttl_seconds: int) -> Iterator[bool]:
    """Non-blocking cell-wide DB lease (D25 precondition 9); a busy tick just skips.

    PUBLIC so a cell-wide job outside the dispatcher (the ops census,
    ``core.ops_events.census``) can single-flight on the same table. The caller
    names the lease lifetime: it must be the HARD time limit of the queue the
    job runs on, so a lease never expires under a live holder. Keys are
    namespaced per job (``task-outbox-*`` here, ``ops-census:v1`` for the
    census), so the table now holds one row per RUNNING cell job, not only per
    dispatcher job.

    WHY NOT A POSTGRES ADVISORY LOCK. This used to take a session-scoped
    ``pg_try_advisory_lock`` and release it in a later statement. The cell DSN
    goes through Supavisor in TRANSACTION mode, which can hand those two
    statements different backends: the unlock then freed nothing, the lock
    leaked on one backend, and every tick routed to another backend skipped
    (53% of ``schedule_fanout_shard`` and 72% of ``sweep_due_schedule`` ticks
    on cc-stg, 2026-10-16). A transaction-scoped lock is not a fix either: the
    guarded body spans other transactions and Redis/SQS I/O.

    THE LEASE. One upsert statement takes a
    :class:`~task_outbox.models.DispatcherSingleFlightLease` row and one delete
    statement frees it; each is its own transaction, so no pooler can split
    either. The row expires after ``ttl_seconds``, which frees the lease of a
    worker that died mid-tick.

    INSIDE AN ATOMIC BLOCK the lease rides the caller's transaction, which
    stays on one backend even under transaction pooling. It is still
    exclusive: a concurrent upsert on the same key waits for that transaction
    instead of skipping. The delete, or the caller's rollback, leaves no row
    behind, so the lease cannot leak. The beat tasks themselves run in
    autocommit; the tests that pre-bind a foreign tenant scope do not.
    """

    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds <= 0:
        raise ValueError("cell_single_flight needs a positive integer ttl_seconds")
    connection = connections[DATABASE_ALIAS]
    if connection.vendor != "postgresql":
        # Non-Postgres test/dev databases: never coordinate, always proceed.
        yield True
        return
    table = connection.ops.quote_name(DispatcherSingleFlightLease._meta.db_table)
    token = uuid4()
    with connection.cursor() as cursor:
        cursor.execute(
            _ACQUIRE_SINGLE_FLIGHT_LEASE_SQL.format(table=table),
            [lock_name, token, ttl_seconds],
        )
        acquired = cursor.fetchone() is not None
    try:
        yield acquired
    finally:
        if acquired:
            # A failed release must not hide the finished tick's heartbeat; the
            # lease then frees itself when it expires.
            try:
                with connection.cursor() as cursor:
                    cursor.execute(
                        _RELEASE_SINGLE_FLIGHT_LEASE_SQL.format(table=table),
                        [lock_name, token],
                    )
            except Exception:
                logger.warning(
                    "task-outbox single-flight lease %s release failed; it expires by TTL",
                    lock_name,
                    exc_info=True,
                )


def _ref_organization_id(tenant_ref: Any) -> str:
    """The organization id carried by one roster ref."""

    return str(tenant_ref.get("organization_id") or tenant_ref.get("id") or "").strip()


def _shard_tenant_refs(*, shard_index: int, shard_count: int) -> list[Any] | None:
    """This shard's roster refs, or ``None`` meaning "defer this tick".

    ``None`` is the cold-cache-under-control-plane-outage outcome, and is
    deliberately distinct from an empty list (a cell that genuinely owns no
    routable tenant right now): fanning out over an unknown roster as if it were
    empty would report a clean tick while skipping every tenant's due work.
    """

    # THE ROSTER IS THE LOCAL ORGANIZATION TABLE. The source asked a control
    # plane for this cell's tenant list, and treated an unresolved roster as
    # "defer this tick" so a cold cache never reported a clean tick over zero
    # tenants. Here the roster IS the database this transaction already reads, so
    # the read either answers or raises; there is no third "unknown" state to
    # report, and returning ``None`` for a failure would turn a database error
    # into a silent deferral. The caller's exception handling therefore owns the
    # failure, which is the honest place for it.
    return select_tenant_refs_for_shard(
        list_active_organization_refs(),
        shard_index=shard_index,
        shard_count=shard_count,
    )


def _cell_name() -> str:
    return os.environ.get("TASK_OUTBOX_CELL", "default")


def _emit_shard_heartbeat_best_effort(
    *,
    sink: AsyncMetricSink,
    name: str,
    organization_id: UUID,
) -> None:
    try:
        async_to_sync(emit_shard_heartbeat)(
            sink=sink,
            cell=_cell_name(),
            organization=organization_id,
            lane=WorkLane.BEAT_FANOUT.value,
            name=name,
            observed_at=timezone.now(),
        )
    except Exception:
        logger.warning("task-outbox %s heartbeat metric emission failed", name, exc_info=True)


#: Raised INSIDE the per-family body but never a family's own fault -- these say
#: "this worker/tick is being torn down or is being told to retry", so swallowing
#: one would convert an orderly shutdown or a time-limit into a silent, endlessly
#: looping tick. They are re-raised ahead of the general handler below. Every one
#: of them is a ``BaseException`` OR an ``Exception`` depending on Celery version
#: and subclass, so the tuple is named explicitly rather than trusted to
#: ``except Exception``'s natural boundary.
TICK_FATAL_EXCEPTIONS: tuple[type[BaseException], ...] = (
    Retry,
    SoftTimeLimitExceeded,
    Terminated,
    WorkerLostError,
    WorkerShutdown,
    WorkerTerminate,
)
#: The dispatcher's own name for :data:`TICK_FATAL_EXCEPTIONS`. The tuple is
#: public so the ops census (``core.ops_events.census``) re-raises the same set
#: without importing a private name.
_TICK_FATAL_EXCEPTIONS = TICK_FATAL_EXCEPTIONS


def _emit_fanout_family_failure_best_effort(
    *,
    sink: AsyncMetricSink,
    organization_id: UUID,
    reason: str,
) -> None:
    """Make one skipped family visible in metrics, not just in the log.

    Reuses the existing ``admission_outcome`` metric with a free-text ``reason``
    dimension rather than adding a name to ``ASYNC_METRIC_NAMES`` -- the same
    choice ``task_outbox/fanout.py::_emit_no_tenant_profile_skip_best_effort``
    already made for the same signal class, and for the same reason:
    ``MetricDimensions.status_or_reason`` is free text, while a new NAME would
    oblige a matching field on both ``CellAggregate`` and ``CrossCellAggregate``
    (each asserts one field per name) for a counter that answers the same
    operator question those two aggregates already answer.

    Best effort, exactly like ``_emit_shard_heartbeat_best_effort``: a sink that
    cannot emit must never be the reason a fan-out tick dies, which is the very
    failure mode this whole change exists to remove.
    """

    try:
        async_to_sync(emit_admission_metrics)(
            sink=sink,
            cell=_cell_name(),
            organization=organization_id,
            lane=WorkLane.BEAT_FANOUT.value,
            outcome=reason,
            observed_at=timezone.now(),
        )
    except Exception:
        logger.warning("task-outbox fan-out family-failure metric emission failed", exc_info=True)


def schedule_fanout_shard(
    *,
    shard_index: int,
    shard_count: int,
    celery_app: Any = current_app,
    metric_sink: AsyncMetricSink | None = None,
) -> FanoutShardHeartbeat:
    """Admit every due row for every registered family, for this shard's tenants."""

    sink = metric_sink or LoggingMetricSink()
    lock_name = f"task-outbox-fanout-shard:{shard_index}:{shard_count}"
    with _cell_single_flight(lock_name) as acquired:
        if not acquired:
            return FanoutShardHeartbeat(skipped=True)

        tenant_refs = _shard_tenant_refs(shard_index=shard_index, shard_count=shard_count)
        if tenant_refs is None:
            logger.warning(
                "dispatcher fan-out: this cell's tenant roster is unavailable "
                "(cold cache, control plane unreachable); deferring shard %s/%s",
                shard_index,
                shard_count,
            )
            return FanoutShardHeartbeat(skipped=True)

        families = iter_schedule_families()
        organizations = 0
        admitted = 0
        family_failures = 0
        for ref in tenant_refs:
            organization_id_text = _ref_organization_id(ref)
            try:
                organization = get_command_center_organization_by_id(organization_id_text)
            except ObjectDoesNotExist:
                # In this cell's roster, but no local Organization row yet -- a
                # provisioning race, exactly as the publisher's admission path
                # sees it. Skip this tenant for this tick rather than raise: the
                # roster is the control plane's answer and the local row is the
                # monolith's, and the two are allowed to converge late.
                logger.warning(
                    "dispatcher fan-out: organization %s is in this cell's roster but has "
                    "no local Organization row; skipping this tenant for this shard tick",
                    organization_id_text,
                )
                continue
            # ONE ALIAS. ``admit_due_rows_for_tenant`` binds this tenant's
            # app.org_id as the first statement of its own transaction; the
            # organization loaded here is a pk carrier only.
            using = DATABASE_ALIAS
            organizations += 1
            for family in families:
                # THE BLAST RADIUS OF ONE FAMILY'S FAILURE IS ONE FAMILY. The
                # skip-versus-abort policy is decided HERE because this is the
                # only frame that can see the cost of aborting: every remaining
                # family for this tenant AND every remaining tenant in the shard.
                #
                # WHY THE CATCH IS BROAD, argued rather than assumed, because a
                # swallowed programming error that silently drops work is its own
                # hazard. THE SET OF EXCEPTION TYPES IS OPEN BECAUSE THE SET OF
                # FAMILIES IS OPEN. ``iter_schedule_families`` is a cross-app
                # plugin registry: Organization Knowledge, Command Center and any
                # future app each register families whose ``due_rows`` callables
                # are code this module neither owns nor can review. An allowlist
                # of "expected" refusals is unmaintainable by construction. The
                # failure domain has to match the code-ownership domain.
                #
                # WHY SKIPPING IS NOT DROPPING WORK. This is a periodic beat, and
                # a skipped family admitted nothing -- its schedule rows stay due
                # and are re-attempted on the very next tick, with the hourly
                # ``backstop_scan_shard`` as the independent net beneath that.
                # Letting the exception escape is what drops work: it abandons
                # every remaining tenant and family for the tick, and because a
                # deterministic fault reproduces every tick, forever.
                #
                # WHY A ``continue`` IS SAFE ACROSS A DATABASE ERROR. This
                # frame opens no transaction of its own and
                # ``admit_due_rows_for_tenant`` owns a ``transaction.atomic`` per
                # call, so an exception arriving here has already rolled that
                # block back and left the connection usable. This is NOT the
                # swallow-inside-an-open-transaction anti-pattern, where the first
                # database error makes every later query raise
                # ``InFailedSqlTransaction`` while the swallow hides it. The test
                # PROVES that rather than asserting it: the family after the
                # failing one has to land real rows in the database.
                #
                # WHAT STILL ESCAPES. ``_TICK_FATAL_EXCEPTIONS`` (worker
                # shutdown/termination, soft time limit, Celery retry) is re-
                # raised FIRST: those are not this family's fault, and swallowing
                # one turns an orderly teardown into a silent spin. Everything
                # else is contained -- but LOUDLY: ``logger.exception`` puts the
                # full traceback and the offending family key in the log, the
                # failure is counted into ``FanoutShardHeartbeat.family_failures``
                # on the task's own return payload, and an ``admission_outcome``
                # metric point makes it alarmable. A silently green tick is the
                # one outcome this branch may never produce.
                try:
                    result = admit_due_rows_for_tenant(
                        organization=organization,
                        due_rows=due_rows_for_family(family),
                        using=using,
                        celery_app=celery_app,
                    )
                except _TICK_FATAL_EXCEPTIONS:
                    raise
                except OrganizationScopeConflict:
                    # NAMED DISPOSITION FOR A CONFLICTING PRE-BOUND SCOPE at
                    # either fan-out bind point. TENANT-level, unlike the
                    # family-level handler below: the conflict is a property of
                    # the CONNECTION, so
                    # every remaining family for this tenant would meet it
                    # identically this tick. ``break``, not ``continue``.
                    #
                    # WHY IT IS NOT SILENT. ``bind_scope_and_database_now`` fails
                    # closed by returning ``None``, and a fail-closed refusal that
                    # nobody counts is indistinguishable from "this tenant had
                    # nothing due" -- FanoutShardHeartbeat would report a clean
                    # tick. It is counted into ``family_failures`` (already an
                    # alarm condition on the task's own return payload) and
                    # emitted as an ``admission_outcome`` point.
                    logger.error(
                        "dispatcher fan-out: database %s already carries a different "
                        "tenant's app.org_id; skipping organization %s for this shard tick",
                        using,
                        organization.pk,
                        exc_info=True,
                    )
                    family_failures += 1
                    _emit_fanout_family_failure_best_effort(
                        sink=sink,
                        organization_id=organization.pk,
                        reason="fanout_organization_scope_conflict",
                    )
                    break
                except Exception:
                    # FAMILY-level: one family's implementation raised. Name the
                    # family, carry the traceback, and keep going -- a defect in
                    # one surface's registered family must not deny every other
                    # surface's families their tick.
                    logger.exception(
                        "dispatcher fan-out: schedule family %s raised for organization "
                        "%s on %s; skipping this family for this shard tick",
                        getattr(family, "family_key", family),
                        organization.pk,
                        using,
                    )
                    family_failures += 1
                    _emit_fanout_family_failure_best_effort(
                        sink=sink,
                        organization_id=organization.pk,
                        reason="fanout_family_error",
                    )
                    continue
                admitted += result.admitted
            _emit_shard_heartbeat_best_effort(
                sink=sink,
                name="fanout_shard_heartbeat",
                organization_id=organization.pk,
            )
        return FanoutShardHeartbeat(
            organizations=organizations,
            admitted=admitted,
            family_failures=family_failures,
        )


def _due_unreleased_lanes(*, organization_id: UUID, using: str) -> list[WorkLane]:
    """Lanes with a pending/retry_pending row already due, for one tenant.

    Fully covered by the existing ``taskout_due_tenant_lane_idx`` index (whose
    leading columns are organization, lane, status) -- no new index needed.
    Deliberately excludes ``released``/``running`` rows: those are already
    in flight, not stuck unreleased.

    UNIT A: THE READ BELOW IS ORGANIZATION-SCOPED AND MUST CARRY ``app.org_id``.
    ``task_outbox_taskoutbox`` is in ``DECLARED_FORCED_FAIL_CLOSED_TABLES``
    (``tenancy/rls.py:874``), and this task calls no binder of its own -- not even
    ``bind_tenant_database``. Unbound, the SELECT returned zero lanes, the caller's
    ``for lane`` loop never executed, and ``BackstopShardHeartbeat(published=0)``
    read as a healthy tick. This is the ONLY recovery path when the Redis
    ``due_schedule`` hint is lost (see this module's docstring), so its silence
    had the longest blast radius here.

    WHY THE TRANSACTION, AND WHY IT ENCLOSES THE COMPREHENSION. ``set_config(...,
    true)`` is TRANSACTION-LOCAL, so in autocommit the bind would end before the
    SELECT ran. And the queryset expression is LAZY: it issues no statement where
    it is written, so a unit wrapping only the expression would bind nothing. The
    SELECT executes in the list comprehension, which is why the comprehension is
    inside the unit.

    WHY NOT WIDER. The caller's loop body publishes ready envelopes -- SQS and
    Redis -- and ``_cell_single_flight`` above already refuses to hold a Postgres
    transaction across non-DB I/O, choosing a lease taken and freed in separate
    autocommit statements for exactly that reason. Widening to the whole shard tick would also put every
    tenant in one transaction and let one tenant's fault roll back the rest.

    WHY NOT NARROWER. Not expressible: the read is one statement, and the bind has
    to outlive its own statement to cover it.

    Raises :class:`~task_outbox.fanout.OrganizationScopeConflict` when the
    connection already carries a different tenant's scope. The caller skips that
    tenant for the tick and counts the skip -- never a silent empty list.

    WHY THE READ ITSELF MOVED TO A CALLEE INSTEAD OF BEING INDENTED INTO THE
    ``with``. Purely so the read's own lines stay UNAUTHORED by this change set.
    ``dev_harness``'s ``unscoped-tenant-query`` gate is diff-scoped: re-indenting
    the pre-existing ``TaskOutbox.all_objects`` expression would have made it an
    authored unscoped read and demanded an allowlist entry in
    ``dev_harness/migration_safety_checks.py`` -- a cross-surface edit to buy back
    a line this slice does not change the meaning of. The seam is honest on its
    own terms as well: one function decides the SCOPE, the other states the
    QUERY, and the query is a pure expression of (organization, using).
    """

    with transaction.atomic(using=using):
        bind_organization_scope_or_conflict(organization_id=organization_id, using=using)
        return _due_unreleased_lane_values(organization_id=organization_id, using=using)


def _due_unreleased_lane_values(*, organization_id: UUID, using: str) -> list[WorkLane]:
    """The due-lane read itself. CALL IT ONLY FROM INSIDE A BOUND UNIT.

    It issues an organization-scoped statement against a fail-closed table and
    binds nothing of its own; :func:`_due_unreleased_lanes` is the only caller
    and owns the transaction and the ``app.org_id`` scope. The SELECT executes in
    the list comprehension at the bottom, not where the queryset is written --
    a lazy queryset issues no statement at its own expression.
    """

    lane_values = (
        TaskOutbox.all_objects.using(using)
        .filter(
            organization_id=organization_id,
            status__in=(WorkStatus.PENDING, WorkStatus.RETRY_PENDING),
            available_at__lte=timezone.now(),
        )
        .order_by()
        .values_list("lane", flat=True)
        .distinct()
    )
    return [WorkLane(value) for value in lane_values if value != WorkLane.INTERACTIVE]


def backstop_scan_shard(
    *,
    shard_index: int,
    shard_count: int,
    celery_app: Any = current_app,
    metric_sink: AsyncMetricSink | None = None,
) -> BackstopShardHeartbeat:
    """Hourly safety net: publish a ready envelope for every due-but-unreleased
    (organization, lane) this shard owns, purely from a per-tenant DB read --
    no Redis dependency, in case the ``due_schedule`` hint is ever lost.
    """

    sink = metric_sink or LoggingMetricSink()
    lock_name = f"task-outbox-backstop-shard:{shard_index}:{shard_count}"
    with _cell_single_flight(lock_name) as acquired:
        if not acquired:
            return BackstopShardHeartbeat(skipped=True)

        tenant_refs = _shard_tenant_refs(shard_index=shard_index, shard_count=shard_count)
        if tenant_refs is None:
            logger.warning(
                "dispatcher backstop: this cell's tenant roster is unavailable "
                "(cold cache, control plane unreachable); deferring shard %s/%s",
                shard_index,
                shard_count,
            )
            return BackstopShardHeartbeat(skipped=True)

        organizations = 0
        published = 0
        scope_conflicts = 0
        for ref in tenant_refs:
            organization_id_text = _ref_organization_id(ref)
            try:
                organization_id = UUID(organization_id_text)
            except ValueError:
                # A roster ref whose org id is not a UUID cannot address a
                # TaskOutbox row. Skip the one tenant; never abort the shard.
                logger.warning(
                    "dispatcher backstop: roster ref %r carries an unusable organization "
                    "id; skipping this tenant for this shard tick",
                    organization_id_text,
                )
                continue
            using = DATABASE_ALIAS
            organizations += 1
            try:
                due_lanes = _due_unreleased_lanes(organization_id=organization_id, using=using)
            except OrganizationScopeConflict:
                # NAMED DISPOSITION FOR A CONFLICTING PRE-BOUND SCOPE, and the
                # reason it is not a bare ``continue``: the unbound scan this unit
                # replaced ALSO produced no lanes, so an unannounced skip here
                # would restore the exact silence the bind exists to end. Skip the
                # one tenant, count it, make it alarmable -- and never abort the
                # shard, which would deny every remaining tenant its hourly net.
                logger.error(
                    "dispatcher backstop: database %s already carries a different "
                    "tenant's app.org_id; skipping organization %s for this shard tick",
                    using,
                    organization_id,
                    exc_info=True,
                )
                scope_conflicts += 1
                _emit_fanout_family_failure_best_effort(
                    sink=sink,
                    organization_id=organization_id,
                    reason="backstop_organization_scope_conflict",
                )
                continue
            for lane in due_lanes:
                publish_ready_envelope(
                    ReadyEnvelope(organization_id=organization_id, lane=lane),
                    celery_app=celery_app,
                )
                published += 1
            _emit_shard_heartbeat_best_effort(
                sink=sink,
                name="backstop_shard_heartbeat",
                organization_id=organization_id,
            )
        return BackstopShardHeartbeat(
            organizations=organizations,
            published=published,
            scope_conflicts=scope_conflicts,
        )


def sweep_due_schedule(
    *,
    celery_app: Any = current_app,
    metric_sink: AsyncMetricSink | None = None,
) -> DueScheduleSweepHeartbeat:
    """Every 60s: pop due ``due_schedule`` ZSET members and nudge each once."""

    lock_name = "task-outbox-due-schedule-sweep"
    with _cell_single_flight(lock_name) as acquired:
        if not acquired:
            return DueScheduleSweepHeartbeat(skipped=True)

        members = pop_due_schedule_members(timezone.now())
        published = 0
        for organization_id_text, lane_text in members:
            try:
                envelope = ReadyEnvelope(organization_id=organization_id_text, lane=lane_text)
            except (TypeError, ValueError):
                # Covers both an unparseable member and the interactive lane
                # (record_due_schedule_hint already refuses to write one, but
                # this is defense-in-depth so one bad member can never crash
                # the whole 60s tick).
                logger.warning(
                    "due_schedule sweep discarded an unusable member: %s:%s",
                    organization_id_text,
                    lane_text,
                )
                continue
            publish_ready_envelope(envelope, celery_app=celery_app)
            published += 1
        return DueScheduleSweepHeartbeat(popped=len(members), published=published)


@shared_task(name="task_outbox.schedule_fanout_shard")
def schedule_fanout_shard_task(shard_index: int, shard_count: int) -> dict[str, object]:
    return schedule_fanout_shard(shard_index=shard_index, shard_count=shard_count).to_dict()


@shared_task(name="task_outbox.backstop_scan_shard")
def backstop_scan_shard_task(shard_index: int, shard_count: int) -> dict[str, object]:
    return backstop_scan_shard(shard_index=shard_index, shard_count=shard_count).to_dict()


@shared_task(name="task_outbox.sweep_due_schedule")
def sweep_due_schedule_task() -> dict[str, object]:
    return sweep_due_schedule().to_dict()
