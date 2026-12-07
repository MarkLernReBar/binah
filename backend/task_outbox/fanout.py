"""Generic TaskOutbox row-writing substrate for schedule fan-out.

Generalizes ``ai_agents/scheduled_proactive.py``'s
``enqueue_due_schedules_for_organization``: one tenant transaction, an
advisory lock held for its duration keyed on the organization id
(serializing concurrent fan-out for that one tenant --
:func:`_acquire_fanout_admission_lock`; NOT a ``SELECT ... FOR UPDATE`` on
the organization row, since D22 DR1 row
``dr1_task_outbox_tenant_bind_reads_a_pinned_model_on_the_tenant_alias``'s
fanout-lock relocation), a caller-supplied due-row generator, and
``task_outbox.enqueue.enqueue_work``'s existing idempotent-replay/pending-cap/
advisory-lock machinery reused unchanged.

Also hosts the tenant-hash sharding primitives shared by the dispatcher's
fan-out and hourly backstop beat tasks (``dispatcher.py``) -- one shared
setting and one shared function, so the two mechanisms can never disagree on
which shard owns which tenant.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterable
from uuid import UUID

from celery import current_app
from django.conf import settings
from django.db import connections, transaction
from django.utils import timezone

from task_outbox.contracts import (
    BoundEffectAuthority,
    Principal,
    ReadyEnvelope,
    WorkLane,
)
from task_outbox.due_schedule import record_due_schedule_hint
from task_outbox.enqueue import PendingCapacityExceeded, enqueue_work
from task_outbox.envelope import publish_ready_envelope
from task_outbox.observability import AsyncMetricSink, LoggingMetricSink
from task_outbox.sweep import bind_scope_and_database_now

logger = logging.getLogger(__name__)


class OrganizationScopeConflict(RuntimeError):
    """The connection already carries a DIFFERENT tenant's ``app.org_id``.

    A NAMED DISPOSITION, DELIBERATELY, AND NOT AN EMPTY RESULT.
    ``bind_scope_and_database_now`` (``task_outbox/sweep.py:43``) fails closed by
    returning ``None``: its ``WHERE existing_scope.org_scope IS NULL OR =
    %s`` at ``sweep.py:65-66`` yields no row when the connection is already bound
    to some other tenant. Every org-scoped statement that followed would then read
    ZERO ROWS under a fail-closed policy -- the exact silent-success failure the
    binds in this module exist to remove. Raising instead of returning an empty
    list forces the caller to SKIP the tenant, COUNT the skip into its heartbeat,
    and emit an ``admission_outcome`` metric point.

    Both callers treat it as TENANT-level rather than family-level: the conflict
    is a property of the connection, so every remaining family for this tenant
    would meet it identically this tick.
    """

    def __init__(self, *, organization_id: Any, using: str) -> None:
        self.organization_id = organization_id
        self.using = using
        super().__init__(
            f"database {using!r} already carries a different tenant's app.org_id; "
            f"refusing to run organization-scoped work for organization {organization_id}"
        )


def bind_organization_scope_or_conflict(*, organization_id: Any, using: str) -> datetime:
    """Bind ``app.org_id`` for this transaction, or fail closed by name.

    THE MECHANISM IS ``bind_scope_and_database_now``, NOT
    ``tenancy.rls.tenant_database_unit``, and the difference is the whole reason
    this helper exists. ``bind_organization_session`` returns ``True`` and issues
    NO ``set_config`` when ``rls_enabled()`` is False (``tenancy/rls.py:324-325``),
    and ``TENANT_RLS_ENABLED`` defaults False in minimal Django settings, so a
    unit wrapper here would satisfy the bind census and bind NOTHING. task_outbox
    is the SUBSTRATE and must bind in BOTH configurations: a tenant database may
    enforce RLS policies at the database level while the app-side flag is still
    off, the two being independent by design (``task_outbox/celery.py:433-440``).
    ``bind_scope_and_database_now`` issues ``set_config('app.org_id', %s, true)``
    at ``sweep.py:60`` with no ``rls_enabled()`` gate. No new raw ``set_config`` is
    authored here; ``task_outbox/sweep.py`` is the standing precedent for calling
    the helper from outside the raw-write allowlist.

    CALL IT AS THE FIRST STATEMENT INSIDE AN OPEN ``transaction.atomic(using=...)``.
    The third argument to ``set_config`` is ``true``, meaning TRANSACTION-LOCAL: in
    autocommit the bind ends with the statement that set it, before the statement
    it was meant to cover ever runs.

    Returns the database clock read in the same statement, so a caller that needs
    ``statement_timestamp()`` does not pay a second round trip.
    """

    scope = bind_scope_and_database_now(organization_id=organization_id, using=using)
    if scope is None:
        raise OrganizationScopeConflict(organization_id=organization_id, using=using)
    bound_org, database_now = scope
    if str(bound_org) != str(organization_id):
        # Belt to the brace above, and the same second check
        # the single-row recovery path already makes: the predicate should make
        # this unreachable, and a scope that disagrees anyway must never be
        # treated as a successful bind.
        raise OrganizationScopeConflict(organization_id=organization_id, using=using)
    return database_now


@dataclass(frozen=True, slots=True)
class DueRowAdmission:
    """One row a schedule source wants admitted for a tenant, this call."""

    task_name: str
    lane: WorkLane
    payload: dict
    principal: Principal
    available_at: datetime
    request_hash: str
    priority: int = 0
    idempotency_key: str | None = None
    authority_ref: BoundEffectAuthority | None = None


@dataclass(frozen=True, slots=True)
class FanoutAdmissionResult:
    organization_id: UUID
    admitted: int = 0
    duplicate: int = 0
    capacity_denied: int = 0
    immediate_published: int = 0
    hinted: int = 0


def _acquire_fanout_admission_lock(*, connection, organization_id: Any) -> None:
    """Serialize fan-out admission for one tenant, for the caller transaction.

    D22 DR1 row ``dr1_task_outbox_tenant_bind_reads_a_pinned_model_on_the_tenant_alias``
    (fanout-lock relocation): this replaces a ``SELECT ... FOR UPDATE`` on the
    PINNED ``users.Organization`` row
    (``tenant_bind.require_colocated_organization(organization, using,
    lock=True)``) with a transaction-scoped advisory lock keyed on the
    organization id, taken directly on the caller's own connection. Same
    idiom as :func:`task_outbox.drain.release_due`'s per-(org, lane) mutex and
    :func:`task_outbox.enqueue._acquire_intake_mutex`'s per-(org, lane)
    intake mutex — both already serialize on ``str(organization_id)`` this
    way rather than locking a row. It gives the SAME transaction-scoped
    mutual exclusion the row lock did (blocks a concurrent fan-out call for
    this tenant until the first commits or rolls back), without reading the
    pinned relation at all: `users` is pinned, so that relation is not
    guaranteed to exist on `using`, which is exactly what this row is about.
    """

    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('task-outbox-fanout:' || %s, 0))",
            [str(organization_id)],
        )


def admit_due_rows_for_tenant(
    *,
    organization: Any,
    due_rows: Callable[[Any, str], Iterable[DueRowAdmission]],
    using: str = "default",
    celery_app: Any = current_app,
    metric_sink: AsyncMetricSink | None = None,
) -> FanoutAdmissionResult:
    """Admit every due row a schedule source yields for one tenant, in one transaction.

    Ruling A6.5 in ``dev_harness/architecture_north_star.yaml`` ratifies "no
    per-tick EngineRun" for TaskOutbox schedule-registry-admitted families, and
    specifies a recorded signal set instead. That signal set is already
    implemented in ``task_outbox/observability.py`` (``ASYNC_METRIC_NAMES``
    includes ``released`` and ``tick_releases``, both cell/org/lane-dimensioned
    count metrics). ``command_center/tasks.py::_dispatch_org_scoped_integration_task``
    -- the LEGACY per-org dispatcher pattern still used by families not yet
    migrated -- opens a per-tick ``EngineRun``+``EngineRunStep`` and records a
    ``value_attribution`` counter (``{"scheduled_X_dispatches": 1}`` per org per
    tick). That legacy counter has NO successor inside this function (the
    schedule-registry admission path), and needs none: ``released``/
    ``tick_releases`` already carry a strictly higher-fidelity version of the
    same signal (emitted per admitted row, not just once per org per dispatcher
    tick).

    ``value_attribution`` is RETIRED for any family migrated onto
    ``task_outbox.schedule_registry``; do not reintroduce a per-tick
    ``EngineRun`` to preserve it. A leaf that wants its own value-tracking
    signal may open its own run-tracking record itself -- an ``EngineRun``, or
    a domain-specific record the way
    ``capacitor/services/nightly.py::run_capacitor_nightly_for_organization``
    opens its own ``CapacitorNightlyRun`` end-to-end inside one
    ``transaction.atomic()`` (NOT literally a Command Center ``EngineRun`` --
    a same-shaped pattern, not that class) -- this function does not own that
    decision for it.

    ``due_rows`` is called with ``organization`` and ``using``, inside the
    transaction :func:`_acquire_fanout_admission_lock` has already serialized
    for this tenant, and may yield any number of :class:`DueRowAdmission` values. A
    :class:`~task_outbox.enqueue.PendingCapacityExceeded` denial on one row is
    a soft, per-row failure -- it never aborts the tenant's other rows.

    A row admitted with ``available_at`` already due gets an immediate ready
    envelope; a row admitted for a genuinely future ``available_at`` gets a
    Redis due-schedule hint instead, so the 60s sweep (not the hourly
    backstop) picks it up. Both signals are deduplicated per lane: many rows
    admitted into the same (organization, lane) in one call publish or hint
    exactly once -- a true fan-in, never one broker message per row.

    ``using`` names the one configured database, and the admission lock below is
    taken on that same alias.

    THE TENANT-PROFILE GATE IS GONE, WITH THE TABLE IT READ. The source refused
    to admit anything for a tenant with no registered ``TenantContractSet``,
    because a downstream capability write would otherwise discover the gap deep
    inside a transaction. Binah has no tenant contract sets: the tenant's plan is
    its licensing subscription (``licensing``), and a capability that the plan
    does not entitle is refused at the capability door with an entitlement reason
    -- a named refusal at the point of intent, which is where the operator can
    act on it. There is no second registration a scheduled family could be
    missing. ``metric_sink`` defaults to
    :class:`~task_outbox.observability.LoggingMetricSink`, the same default every
    other dispatcher-side emitter in this package uses.

    RAISES :class:`OrganizationScopeConflict` when the connection named by
    ``using`` already carries a DIFFERENT tenant's ``app.org_id`` at either of
    this function's two bind points. That is a fail-closed refusal, not a zero
    result: the caller must skip the tenant for this tick and say so. The
    dispatcher does exactly that -- see ``dispatcher.py``'s
    ``OrganizationScopeConflict`` handler, which counts the skip into
    ``FanoutShardHeartbeat.family_failures`` and emits an ``admission_outcome``
    point before moving to the next tenant.
    """

    if not isinstance(using, str) or not using.strip():
        raise ValueError("using must name the owning organization database")

    sink = metric_sink or LoggingMetricSink()

    admitted = 0
    duplicate = 0
    capacity_denied = 0
    due_now_lanes: set[WorkLane] = set()
    delayed_lane_earliest: dict[WorkLane, datetime] = {}

    with transaction.atomic(using=using):
        # UNIT B2, AND IT IS THE FIRST STATEMENT IN THIS TRANSACTION ON PURPOSE.
        # Everything below runs inside one tenant transaction, so one bind covers
        # the admission lock, every ``due_rows`` statement, the ``existed`` probe
        # and each ``enqueue_work`` savepoint uniformly.
        #
        # WHY NOT LEAN ON ``enqueue_work``'s OWN BIND. ``task_outbox/enqueue.py:81``
        # already binds, transaction-locally, ON THE FIRST CANDIDATE. Relying on
        # that would leave candidate 1's ``due_rows`` step and ``existed`` probe
        # UNBOUND and candidates 2..N bound -- a non-deterministic split inside a
        # single transaction. Binding here makes every statement in the loop
        # uniformly bound, and ``enqueue.py:73-79`` then reads back an EQUAL value
        # and restamps; it raises ``OrganizationDatabaseMismatchError`` only for a
        # DIFFERENT organization, which cannot arise inside a same-org unit.
        #
        # THE REGISTERED FAMILIES ARE THE POINT. ``due_rows`` is a cross-surface
        # callable (``schedule_registry.due_rows_for_family``); after this bind its
        # org-scoped reads execute BOUND for the first time. A family that raises
        # here -- e.g. one that binds a DIFFERENT organization and meets
        # ``OrganizationDatabaseMismatchError`` -- is contained by the dispatcher's
        # family_failures path (``dispatcher.py:449-467``), which wraps this whole
        # call: the family is counted, an ``admission_outcome`` point is emitted,
        # and the tick continues with the next family rather than aborting.
        #
        # THE SAVEPOINT AT THE BOTTOM OF THE LOOP ROLLS BACK TO A POINT AFTER THIS
        # BIND, so a ``PendingCapacityExceeded`` denial does not unbind the scope.
        bind_organization_scope_or_conflict(organization_id=organization.pk, using=using)
        # D22 DR1 dr1_task_outbox_tenant_bind_reads_a_pinned_model_on_the_tenant_alias
        # (fanout-lock relocation): serializes concurrent fan-out for this one
        # tenant via an advisory lock keyed on the organization id -- see
        # `_acquire_fanout_admission_lock` for why this replaced a `SELECT ...
        # FOR UPDATE` on the PINNED users.Organization row. `organization` is
        # used for IDENTITY ONLY from here on (never re-loaded, never locked
        # as a row, on ANY alias) -- the same fact release_due and
        # enqueue_work already rest on.
        _acquire_fanout_admission_lock(
            connection=connections[using], organization_id=organization.pk
        )
        for candidate in due_rows(organization, using):
            if not isinstance(candidate, DueRowAdmission):
                raise TypeError("due_rows must yield DueRowAdmission values")
            if WorkLane(candidate.lane) == WorkLane.INTERACTIVE:
                # A scheduled/beat-driven family targeting interactive is a
                # family-definition bug, not a runtime hazard to route around:
                # interactive work bypasses fan-out entirely (direct-publish-
                # on-commit), and a ready envelope for it cannot be published
                # (ReadyEnvelope rejects the lane outright). Fail loud, same
                # posture as release_due's identical guard.
                raise ValueError(
                    "admit_due_rows_for_tenant does not support the interactive "
                    "lane -- interactive work bypasses scheduled fan-out entirely"
                )
            existed = (
                organization.task_outbox_rows.using(using)
                .filter(request_hash=candidate.request_hash)
                .exists()
            )
            try:
                # A nested atomic preserves the tenant transaction (and every
                # row admitted so far) after a retryable capacity denial.
                with transaction.atomic(using=using):
                    row = enqueue_work(
                        organization=organization,
                        task_name=candidate.task_name,
                        lane=candidate.lane,
                        payload=candidate.payload,
                        principal=candidate.principal,
                        available_at=candidate.available_at,
                        request_hash=candidate.request_hash,
                        priority=candidate.priority,
                        using=using,
                        idempotency_key=candidate.idempotency_key,
                        authority_ref=candidate.authority_ref,
                    )
            except PendingCapacityExceeded:
                capacity_denied += 1
                continue
            if existed:
                duplicate += 1
            else:
                admitted += 1
            lane_enum = WorkLane(row.lane)
            # A fresh clock read here, not one captured before this loop ran:
            # due_rows() (e.g. schedule_registry.due_rows_for_family's adapter)
            # may itself compute "now" for a due-now candidate's available_at
            # at yield time, strictly after this function's own entry -- a
            # stale baseline would misclassify that row as delayed by the
            # resulting microsecond skew, every time.
            if row.available_at <= timezone.now():
                due_now_lanes.add(lane_enum)
            else:
                current = delayed_lane_earliest.get(lane_enum)
                if current is None or row.available_at < current:
                    delayed_lane_earliest[lane_enum] = row.available_at

    # Network/Redis side effects happen only after the tenant transaction has
    # committed -- never while it (and the fan-out admission lock) is held open.
    immediate_published = 0
    for lane in due_now_lanes:
        publish_ready_envelope(
            ReadyEnvelope(organization_id=organization.pk, lane=lane),
            celery_app=celery_app,
        )
        immediate_published += 1

    hinted = 0
    for lane, available_at in delayed_lane_earliest.items():
        record_due_schedule_hint(
            organization_id=organization.pk,
            lane=lane.value,
            available_at=available_at,
        )
        hinted += 1

    return FanoutAdmissionResult(
        organization_id=organization.pk,
        admitted=admitted,
        duplicate=duplicate,
        capacity_denied=capacity_denied,
        immediate_published=immediate_published,
        hinted=hinted,
    )


def tenant_ref_shard_index(organization_id: Any, *, shard_count: int) -> int:
    """Deterministic shard assignment for one tenant, stable across processes.

    sha256-based rather than Python's ``hash()``, which is per-process salted
    and would disagree between the fan-out beat and the backstop beat (or
    between two Celery worker processes) on which shard owns which tenant.
    """

    if isinstance(shard_count, bool) or not isinstance(shard_count, int) or shard_count <= 0:
        raise ValueError("shard_count must be a positive integer")
    digest = hashlib.sha256(str(organization_id).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % shard_count


def _tenant_ref_organization_id(tenant_ref: Any) -> str:
    if isinstance(tenant_ref, Mapping):
        raw = tenant_ref.get("organization_id", tenant_ref.get("id"))
        if raw is None:
            raise ValueError("tenant_ref mapping must contain organization_id or id")
        return str(raw)
    return str(tenant_ref)


def select_tenant_refs_for_shard(
    tenant_refs: Iterable[Any],
    *,
    shard_index: int,
    shard_count: int,
) -> list[Any]:
    """Partition ``tenant_refs`` down to the ones owned by ``shard_index``.

    ``tenant_refs`` entries may be a bare organization id, or a mapping
    carrying one under ``organization_id`` or ``id`` (matching
    ``users.command_center_service.list_active_organization_refs``'s shape).
    """

    if isinstance(shard_count, bool) or not isinstance(shard_count, int) or shard_count <= 0:
        raise ValueError("shard_count must be a positive integer")
    if (
        isinstance(shard_index, bool)
        or not isinstance(shard_index, int)
        or not 0 <= shard_index < shard_count
    ):
        raise ValueError("shard_index must be an integer in [0, shard_count)")
    return [
        tenant_ref
        for tenant_ref in tenant_refs
        if tenant_ref_shard_index(
            _tenant_ref_organization_id(tenant_ref),
            shard_count=shard_count,
        )
        == shard_index
    ]


def configured_shard_count() -> int:
    """The single shared shard count for both fan-out and the hourly backstop.

    One shared setting/function, used by both mechanisms -- two independently
    tunable shard counts would risk them disagreeing on which shard owns which
    tenant.
    """

    count = getattr(settings, "TASK_OUTBOX_CELL_SHARD_COUNT", 1)
    if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
        raise ValueError("TASK_OUTBOX_CELL_SHARD_COUNT must be a positive integer")
    return count
