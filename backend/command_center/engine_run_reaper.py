"""Reclaim engine runs abandoned by a crashed or non-graceful worker.

Every RUNNING -> terminal transition in this codebase is an explicit synchronous
call, so a worker that dies mid-run leaves its ``EngineRun`` row RUNNING forever.
``running_engine_run_count`` counted those rows against
``CapacityBudget.max_concurrent_runs`` (default 1), which is how a single
abandoned run throttled an organization's engine permanently.

``command_center.engine_run_lease`` already stops a lapsed run from *counting*,
which is what makes the wedge self-heal without operator action. This module does
the other half: it terminalizes the abandoned rows so the ledger is honest and the
run's queued TaskOutbox work is settled with it.

Deliberately conservative
-------------------------
Terminalizing is irreversible, so this waits far longer than the capacity count
does -- ``reap_after_seconds()``, derived from the widest lease any *TaskOutbox
work lane* can grant (not the ``lanes`` product surface) -- and additionally
refuses to touch a run that still owns non-terminal outbox work.

Between the capacity horizon and the reap horizon a run is excluded from the
capacity count while still holding live outbox work, so capacity can over-admit
against ``max_concurrent_runs``. That is the intended trade: over-admission is
recoverable whereas a permanent capacity wedge is not recoverable at all.

How much duplicate *work* an over-admitted run can cause is bounded per path
rather than globally, so this makes no blanket idempotency claim. The lanes
candidate path, for instance, has no unique constraint on
``lanes_refillcandidate``; its actual bound is the capability-door idempotency
key (``lanes/runtime.py``), not a per-run receipt.

Tenant scope
------------
The whole claim/settle body runs inside ``tenancy.rls.tenant_database_unit``.
That is load bearing, not hygiene: the outbox fence below reads
``task_outbox_taskoutbox``, whose migration ``0001`` installs FORCE ROW LEVEL
SECURITY with a fail-CLOSED policy (``organization_id::text =
current_setting('app.org_id', true)``, with no unset-GUC escape hatch) on every
PostgreSQL deployment, unconditionally. Under the governed non-BYPASSRLS role an
unbound GUC makes that fence return zero rows -- which would read as "this run
owns no queued work" and let the reaper terminalize a run whose work is live.
``tenant_database_unit`` binds as the first statement inside its own atomic and
raises on bind failure, so a scope that cannot be established refuses the pass
instead of silently reaping behind a blind fence.

The unit is necessary but not sufficient: its
``bind_organization_session`` call returns True *without* issuing ``set_config``
when ``TENANT_RLS_ENABLED`` is off, and that flag defaults to False. Since the
policy above is installed regardless of the flag, the pass **verifies** its own
scope with ``_fence_blind_reason`` before it reads the fence, and reports
``tenant_bound`` from that verification rather than from the binder's return
value -- otherwise the one field added to defeat false reassurance could
confidently report a scope that was never established.

Verification, never a second bind. ``app.org_id`` has exactly one writer,
``tenancy.rls.bind_organization_session`` (the singular-authority RLS-GUC row,
spec 3.5 / WS-7); this module is a reader of that GUC and refuses the pass when
the authority did not establish a scope the fence can be trusted under. An
earlier revision issued its own ``set_config`` here, which quietly made the
reaper a competing writer of a GUC the platform requires to have one -- and
papered over a platform-wide misconfiguration that every other reader of the
same table would still be blind to.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from django.db import connections, transaction
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias

from .engine_run_lease import (
    LEASE_EXPIRED_TERMINAL_REASON,
    reap_after_seconds,
    reapable_q,
)
from .models import EngineRun, EngineRunStep

logger = logging.getLogger(__name__)

#: Hard bound on rows claimed per organization per pass, mirroring the bounded
#: scan shape task_outbox.sweep uses.
DEFAULT_REAP_LIMIT = 200
MAX_REAP_LIMIT = 1000


def _rls_enabled_flag() -> bool:
    """Report the RLS posture, defaulting to False if tenancy is unavailable."""

    try:
        from tenancy.rls import rls_enabled
    except Exception:  # pragma: no cover - tenancy app unavailable
        return False
    return bool(rls_enabled())


@dataclass
class ReapReport:
    """Outcome of one reap pass over one organization."""

    organization_id: str = ""
    scanned: int = 0
    reaped: int = 0
    steps_terminalized: int = 0
    reaped_runs: list[dict[str, Any]] = field(default_factory=list)
    #: Runs past the threshold that were deliberately NOT reaped because they
    #: still own non-terminal outbox work. Surfaced explicitly so a run pinned by
    #: a stuck queue row cannot become a second, silent wedge.
    held_back: list[dict[str, Any]] = field(default_factory=list)
    #: True only when this pass VERIFIED, on its own connection, that the outbox
    #: fence cannot hide rows from it -- either ``app.org_id`` is bound to this
    #: organization or row-level security is not active for this role on the fence
    #: table. Never inferred from the RLS binder's return value: that binder
    #: returns True without issuing ``set_config`` when ``TENANT_RLS_ENABLED`` is
    #: off, so trusting it would let this field claim a scope that was never
    #: established. Reported because "scanned 0" and "could not see the rows" are
    #: opposite outcomes that would otherwise produce an identical, reassuring
    #: payload.
    tenant_bound: bool = False
    #: True when ``app.org_id`` itself is bound to this organization. Distinct from
    #: ``tenant_bound``: a BYPASSRLS/superuser connection reads the fence truthfully
    #: with the GUC unset, so the pass is sound while this stays False. An operator
    #: reading False here on a governed role is reading a platform-level bind gap.
    org_guc_bound: bool = False
    #: Populated instead of ``tenant_bound`` when scope establishment failed. The
    #: pass is refused, not downgraded: nothing is claimed and nothing is settled.
    tenant_bind_error: str = ""
    #: Runs that were claimed but whose terminalization raised. Each is isolated in
    #: its own savepoint, so one failure neither rolls back its siblings nor blocks
    #: the newer runs behind it -- candidates are ordered oldest-first, and an
    #: abandoned run is old by definition, so a blocking failure here would rebuild
    #: the permanent wedge this module exists to remove.
    settle_failed: list[dict[str, Any]] = field(default_factory=list)

    def as_payload(self) -> dict[str, Any]:
        return {
            "organization_id": self.organization_id,
            "tenant_bound": self.tenant_bound,
            "org_guc_bound": self.org_guc_bound,
            "tenant_bind_error": self.tenant_bind_error,
            "scanned": self.scanned,
            "reaped": self.reaped,
            "steps_terminalized": self.steps_terminalized,
            "reaped_runs": self.reaped_runs,
            "held_back": self.held_back,
            "held_back_count": len(self.held_back),
            "settle_failed": self.settle_failed,
            "settle_failed_count": len(self.settle_failed),
            # Which configuration produced this report. tenant_bound already says the
            # fence was readable, but an operator still needs to know whether the RLS
            # policies were being enforced when these numbers were produced.
            "rls_enabled": _rls_enabled_flag(),
        }


def _non_terminal_outbox_run_ids(
    *, organization_id, using: str
) -> dict[str, list[dict[str, Any]]]:
    """Return ids of engine runs that still own non-terminal outbox work.

    One query per organization, never one per run: no index covers the
    ``authority_ref`` JSON lookups, so this leads with ``organization`` +
    ``status__in`` to use the tenant/lease index and filters the JSON afterwards.

    The fence is status-only on purpose. Only RUNNING rows carry a lease, and
    settlement nulls the lease on everything it terminalizes, so a
    ``lease_expires_at`` predicate would silently exclude PENDING, RELEASED and
    RETRY_PENDING work -- a RETRY_PENDING row sitting in backoff is viable work
    with no lease at all, and reaping its run would cancel it.
    """

    try:
        from task_outbox.contracts import EngineStageBoundEffectAuthority, WorkStatus
        from task_outbox.models import TaskOutbox
    except Exception:  # pragma: no cover - outbox app unavailable
        return {}

    non_terminal = (
        WorkStatus.PENDING,
        WorkStatus.RELEASED,
        WorkStatus.RUNNING,
        WorkStatus.RETRY_PENDING,
    )
    rows = (
        TaskOutbox.all_objects.using(using)
        .filter(
            organization_id=organization_id,
            status__in=non_terminal,
            authority_ref__kind=EngineStageBoundEffectAuthority.kind,
        )
        .values_list("authority_ref__engine_run_id", "id", "status", "task_name")
    )
    pinned: dict[str, list[dict[str, Any]]] = {}
    for engine_run_id, row_id, status, task_name in rows:
        if not engine_run_id:
            continue
        pinned.setdefault(str(engine_run_id), []).append(
            {"row_id": str(row_id), "status": str(status), "task_name": str(task_name or "")}
        )
    return pinned


#: The one table whose fail-closed FORCE ROW LEVEL SECURITY policy decides whether
#: the outbox fence can answer truthfully. Named as a literal rather than derived
#: from the model so the probe below still runs when the outbox app is unavailable.
_OUTBOX_FENCE_TABLE = "task_outbox_taskoutbox"


def _fence_blind_reason(*, organization_id, using: str) -> tuple[bool, str]:
    """Verify this pass can read the outbox fence. Returns ``(guc_bound, reason)``.

    ``reason`` is empty when the fence is trustworthy; otherwise it says why the
    pass must be refused.

    Read-only by contract. The transaction-local ``app.org_id`` GUC has exactly one
    writer -- ``tenancy.rls.bind_organization_session``, which
    ``tenant_database_unit`` has already called as the first statement of this
    transaction -- so this module verifies the scope rather than competing to issue
    it (singular-authority RLS-GUC row, spec 3.5 / WS-7). Fixing the binder's
    flag-gated no-op is ``tenancy.rls``'s job, not one module's: a reaper that
    silently re-bound for itself left every other reader of the same table blind
    and hid the platform gap instead of reporting it.

    Verification cannot be skipped, because that binder is a deliberate no-op when
    ``TENANT_RLS_ENABLED`` is off (it defaults to off) while
    ``task_outbox_taskoutbox`` carries FORCE ROW LEVEL SECURITY with a fail-closed
    policy on every PostgreSQL deployment regardless of that flag. The fence is
    trustworthy when EITHER the GUC is bound to this organization OR row-level
    security is not active for this role on that table -- a BYPASSRLS or superuser
    connection cannot have rows hidden from it, and ``row_security_active`` answers
    exactly that question, FORCE and role attributes included. Anything else means
    the fence would report "this run owns no queued work" for a run whose work is
    live, which is the one failure this module must never commit.

    Fails closed on its own errors: an unreadable probe is reported as a refusal
    rather than raised, so one organization cannot abort a multi-organization sweep.
    """

    connection = connections[using]
    if connection.vendor != "postgresql":
        # No row-level security to be blinded by; nothing to verify.
        return False, ""
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT current_setting('app.org_id', true), "
                "CASE WHEN to_regclass(%s) IS NULL THEN false "
                "ELSE row_security_active(to_regclass(%s)) END",
                [_OUTBOX_FENCE_TABLE, _OUTBOX_FENCE_TABLE],
            )
            bound_org_id, fence_rls_active = cursor.fetchone()
    except Exception as exc:  # pragma: no cover - probe failure is a refused pass
        return False, f"could not verify tenant scope: {type(exc).__name__}: {exc}"

    guc_bound = str(bound_org_id or "") == str(organization_id)
    if guc_bound or not fence_rls_active:
        return guc_bound, ""
    return guc_bound, (
        f"app.org_id is not bound to {organization_id} on alias {using} while "
        f"row-level security is active on {_OUTBOX_FENCE_TABLE}: the outbox fence "
        "would report live queued work as absent. tenancy.rls."
        "bind_organization_session no-ops while TENANT_RLS_ENABLED is off"
    )


def reap_stale_engine_runs_for_organization(
    *,
    organization,
    limit: int = DEFAULT_REAP_LIMIT,
    apply: bool = False,
    using: str | None = None,
) -> ReapReport:
    """Terminalize abandoned RUNNING runs for one organization.

    Idempotent: a run already terminal is not claimed, and ``finish_engine_run``
    no-ops on an already-terminal row, so re-running this is safe.

    Fail-closed on tenant scope. If ``tenant_database_unit`` cannot bind the
    organization, or if the bind it performed leaves the outbox fence blind (see
    :func:`_fence_blind_reason`), the pass is refused with ``tenant_bound=False``
    and a populated ``tenant_bind_error`` -- reaping behind a fence that cannot see
    live queued work is exactly the failure mode being prevented.

    ``using`` selects the database alias only. Establishing tenant scope is
    unconditional and is never a side effect of alias resolution, so passing an
    explicit alias cannot skip the bind.

    Callers must not already hold a *different* organization's tenant scope;
    ``tenant_database_unit`` rejects that rather than crossing tenants. It also
    clears the organization contextvar on exit, so a pooled Celery worker cannot
    leak this organization's scope into the next task it picks up.
    """

    from tenancy.rls import TenantDatabaseUnitError, tenant_database_unit

    bounded_limit = max(1, min(int(limit or DEFAULT_REAP_LIMIT), MAX_REAP_LIMIT))
    organization_id = getattr(organization, "pk", organization)
    # D22 DR1 (27)+(34): the fallback takes the sanctioned accessor rather than
    # DEFAULT_DB_ALIAS. It never raises and returns DEFAULT_DB_ALIAS at flag-off,
    # with no tenant context and on the shared tier, so today's bytes are
    # unchanged; at flag-on it stops a dedicated tenant's pass from binding and
    # probing the shared database, which reports tenant_bound=True with scanned=0
    # self-consistently because _fence_blind_reason probes the alias it bound.
    alias = using or current_tenant_db_alias()
    report = ReapReport(organization_id=str(organization_id))

    try:
        # Opens transaction.atomic(using=alias) and binds app.org_id as the first
        # statement inside it. Both the fence read and the claim therefore run
        # under the same bound, transaction-local GUC.
        with tenant_database_unit(organization_id, using=alias):
            # The unit alone does not prove the scope took: bind_organization_session
            # returns True WITHOUT issuing set_config when TENANT_RLS_ENABLED is off,
            # and that flag defaults to False, while the task_outbox policy is
            # installed unconditionally on every PostgreSQL deployment. So VERIFY
            # here -- read the GUC and the fence table's row-security posture -- and
            # let tenant_bound report what this pass actually established. Verify,
            # never re-bind: app.org_id has a single writer (tenancy.rls), and a
            # module that binds for itself hides the gap from every other reader.
            guc_bound, blind_reason = _fence_blind_reason(
                organization_id=organization_id, using=alias
            )
            if blind_reason:
                raise TenantDatabaseUnitError(blind_reason)
            report.org_guc_bound = guc_bound
            report.tenant_bound = True
            _claim_and_settle(
                report=report,
                organization_id=organization_id,
                alias=alias,
                bounded_limit=bounded_limit,
                apply=apply,
            )
    except TenantDatabaseUnitError as exc:
        report.tenant_bound = False
        report.org_guc_bound = False
        report.tenant_bind_error = str(exc) or "tenant database unit failed"
        report.scanned = 0
        report.reaped = 0
        report.steps_terminalized = 0
        report.reaped_runs = []
        report.held_back = []
        logger.warning(
            "engine_run_reaper_tenant_scope_refused org=%s alias=%s reason=%s",
            organization_id,
            alias,
            report.tenant_bind_error,
        )
    return report


def _claim_and_settle(
    *,
    report: ReapReport,
    organization_id,
    alias: str,
    bounded_limit: int,
    apply: bool,
) -> None:
    """Claim and settle inside an already-bound tenant database unit.

    Runs entirely within the caller's atomic. The outbox fence is read here, not
    before the transaction opens: work enqueued between a pre-transaction fence
    read and the claim would be invisible to the fence and settled anyway.
    """

    from .runtime_service import finish_engine_run

    now = timezone.now()
    pinned = _non_terminal_outbox_run_ids(organization_id=organization_id, using=alias)

    candidates = list(
        EngineRun.objects.using(alias)
        .select_for_update(skip_locked=True)
        .filter(organization_id=organization_id, status=EngineRun.Status.RUNNING)
        .filter(reapable_q(now))
        .order_by("created_at", "id")[:bounded_limit]
    )
    report.scanned = len(candidates)
    claimed: list[EngineRun] = []
    for run in candidates:
        if str(run.id) in pinned:
            report.held_back.append(
                {
                    "engine_run_id": str(run.id),
                    "engine_key": run.engine_key,
                    "created_at": run.created_at.isoformat(),
                    "reason": "bound_outbox_work_not_terminal",
                    "outbox_rows": pinned.get(str(run.id), []),
                }
            )
            continue
        claimed.append(run)

    if not apply:
        for run in claimed:
            report.reaped_runs.append(_reaped_run_entry(run))
        return

    for run in claimed:
        # One savepoint per run. Without it, an exception from run N would roll the
        # caller's atomic back and DISCARD the successful reaps of runs 1..N-1 --
        # and because candidates are ordered oldest-first and an abandoned run is
        # old by definition, one unreapable run would block every newer run in the
        # organization on every pass, forever. That is the permanent wedge shape
        # relocated into the module built to prevent it.
        #
        # The broad catch belongs HERE, not in settle_engine_run_queued_work: the
        # validator must keep raising InvalidAuthorityBinding so a data-integrity
        # alarm stays an alarm. Keep the validator sharp, make the caller resilient.
        # Snapshot pre-reap metadata before finish_engine_run clears run.lease_expires_at in-place.
        entry = _reaped_run_entry(run)
        try:
            with transaction.atomic(using=alias):
                steps_updated = _reap_one(
                    run=run,
                    organization_id=organization_id,
                    alias=alias,
                    now=now,
                    finish_engine_run=finish_engine_run,
                )
        except Exception as exc:
            report.settle_failed.append(
                {
                    "engine_run_id": str(run.id),
                    "engine_key": run.engine_key,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            logger.exception(
                "engine_run_reaper_settle_failed org=%s run=%s",
                organization_id,
                run.id,
            )
        else:
            report.steps_terminalized += steps_updated
            report.reaped += 1
            report.reaped_runs.append(entry)


def _reaped_run_entry(run) -> dict[str, Any]:
    return {
        "engine_run_id": str(run.id),
        "engine_key": run.engine_key,
        "current_step_key": run.current_step_key,
        "created_at": run.created_at.isoformat(),
        "lease_expires_at": (
            run.lease_expires_at.isoformat() if run.lease_expires_at else None
        ),
    }


def _reap_one(
    *,
    run,
    organization_id,
    alias: str,
    now,
    finish_engine_run,
) -> int:
    """Terminalize one claimed run inside its own savepoint.

    Returns the number of non-terminal steps updated so the caller credits
    ``report.steps_terminalized`` and ``report.reaped`` only after the savepoint
    succeeds without rolling back.
    """

    # Terminalize the run's own non-terminal steps first, so a reaped run
    # does not leave RUNNING steps hanging under a FAILED run.
    steps_updated = (
        EngineRunStep.objects.using(alias)
        .filter(run=run, organization_id=organization_id)
        .exclude(
            status__in=(
                EngineRunStep.Status.COMPLETED,
                EngineRunStep.Status.FAILED,
                EngineRunStep.Status.BLOCKED,
            )
        )
        .update(
            status=EngineRunStep.Status.FAILED,
            blocked_reason=LEASE_EXPIRED_TERMINAL_REASON,
            completed_at=now,
            updated_at=now,
        )
    )
    # Routed through finish_engine_run, never a direct status write, so the
    # settle_engine_run_queued_work RACE BACKSTOP still runs. Not routine
    # adjudication: the fence holds back on {PENDING, RELEASED, RUNNING,
    # RETRY_PENDING} while ENGINE_RUN_QUEUED_STATUSES is the strict subset
    # {PENDING, RETRY_PENDING, RELEASED}, so any run the fence admits has an
    # empty settleable set at fence-read time. The residue that keeps this call
    # load bearing: select_for_update above locks EngineRun, NOT
    # task_outbox_taskoutbox, so a concurrent insert between the fence read and
    # here is unblocked -- and this is what catches it.
    #
    # emit_alert=False: reaping historical orphans already records EngineEvent
    # and structured sweep logs without flooding Command Center with thousands
    # of OPEN ERROR AlertEvent rows when clearing a backlog.
    finish_engine_run(
        run=run,
        status=EngineRun.Status.FAILED,
        blocked_reason=LEASE_EXPIRED_TERMINAL_REASON,
        terminal_reason=LEASE_EXPIRED_TERMINAL_REASON,
        emit_alert=False,
    )
    return steps_updated


def reap_stale_engine_runs(
    *,
    organizations,
    limit: int = DEFAULT_REAP_LIMIT,
    apply: bool = False,
) -> dict[str, Any]:
    """Reap across organizations, returning an aggregate report."""

    reports = [
        reap_stale_engine_runs_for_organization(
            organization=organization, limit=limit, apply=apply
        )
        for organization in organizations
    ]
    return {
        "apply": bool(apply),
        "reap_after_seconds": reap_after_seconds(),
        "scanned": sum(r.scanned for r in reports),
        "reaped": sum(r.reaped for r in reports),
        "steps_terminalized": sum(r.steps_terminalized for r in reports),
        "held_back_count": sum(len(r.held_back) for r in reports),
        # A refused organization contributes zeroes to every counter above, so the
        # aggregate must carry the refusal count or a wholly blind sweep would
        # report the same totals as a clean one.
        "tenant_bind_failures": sum(1 for r in reports if not r.tenant_bound),
        "settle_failed_count": sum(len(r.settle_failed) for r in reports),
        "organizations": [r.as_payload() for r in reports],
    }
