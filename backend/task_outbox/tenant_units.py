"""Short, fail-closed tenant-scoped database units for one shared database.

WHY THIS MODULE EXISTS, AND WHAT IT IS NOT
------------------------------------------

The source tree runs every tenant row on a database of that tenant's own: a
dedicated instance, or a tier-1 shard. The bind therefore had two halves, and
``tenancy/rls`` owned both -- the ``app.org_id`` transaction-local GUC for the
connection, and the tenant-database TOKEN that told the router which alias the
statement belonged on.

Binah has ONE PostgreSQL database for every organization
(``binah/settings.py``: ``TENANT_DB_ROUTING_ENABLED = False``), and isolation is
row-level security keyed on the same ``app.org_id`` setting. So exactly one half
survives -- the GUC bind, which is now the whole of tenant isolation rather than
the app-side companion to an alias. What is left here is that half, with the
source's decision rules intact:

* the organization must be a UUID, and a missing one is REFUSED rather than
  written as an empty bind (an empty ``app.org_id`` matches no row under a
  fail-closed predicate, so it reads as "unbound" while looking intentional);
* a conflicting ambient context or a conflicting live connection bind is a
  refusal, not a rebind -- a wrong-tenant read is the one direction the
  instrument may not err in;
* a unit owns its transaction when the caller owns none, and a passthrough unit
  binds nothing when the connection is already correctly bound;
* exits restore what they found (the caller's ambient organization, and a prior
  physical GUC value the caller's own transaction must keep) instead of merely
  clearing, because ``set_config(..., true)`` outlives a nested block for as long
  as its transaction does.

WHAT IS DELIBERATELY ABSENT
---------------------------

``is_registered_tenant_alias``, ``TenantTier``, ``resolve_tenant_db_binding``,
``bind_tenant_database`` and the alias publication that accompanied them. Those
answer "which database", a question with one answer here. Keeping them as
billable no-ops would be worse than removing them: a no-op bind still reads like
a bind at every call site.

``announce_organization_bind`` STAYS, and it is not a no-op: the worker
substrate's claim, re-arm and enqueue statements write the GUC inside their own
conditional SQL (a ``MATERIALIZED`` CTE that binds only when no scope exists and
confirms an equal one otherwise), so the substrate must REPORT the scope that SQL
returned rather than re-issue a second writer. See its docstring.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator
from uuid import UUID

from django.db import connections, transaction
from django.db.models.query import QuerySet

from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import (
    clear_current_organization,
    get_current_organization_id,
    organization_scope,
    set_current_organization_id,
)
from tenancy.rls import (
    ORG_BIND_RECORD_ATTR,
    _publish_organization_bind,
    bind_organization_session,
    clear_organization_bind_record,
    clear_organization_session,
    organization_bind_is_live,
    organization_bind_value,
)

__all__ = [
    "TenantDatabaseBindFailed",
    "bound_organization_leg",
    "bound_organization_leg_for_read",
    "organization_identity",
    "TenantDatabaseUnitError",
    "announce_organization_bind",
    "bind_organization_session",
    "clear_organization_session",
    "organization_bind_is_live",
    "organization_bind_value",
    "tenant_database_unit",
    "tenant_database_unit_if_unbound",
]


class TenantDatabaseUnitError(RuntimeError):
    """A short tenant-scoped database unit could not be bound safely."""


class TenantDatabaseBindFailed(TenantDatabaseUnitError):
    """The organization bind (``set_config``) did not land on the connection.

    Unlike a malformed or wrong-tenant refusal this is transient for a task: a
    pool process left inside a broken transaction fails it for every task, and a
    clean process does not. A task may retry it. Every handler that catches
    :class:`TenantDatabaseUnitError` still catches it.
    """


def _normalize_organization_id(organization_id: object) -> UUID:
    try:
        return UUID(str(organization_id))
    except (TypeError, ValueError, AttributeError) as exc:
        raise TenantDatabaseUnitError("organization_id must be a UUID") from exc


def _require_requested_alias(using: str) -> str:
    if not isinstance(using, str) or not using.strip() or using not in connections.databases:
        raise TenantDatabaseUnitError("using must name a configured database alias")
    return using


def _refuse_conflicting_ambient_context(normalized_org_id: UUID) -> None:
    """A different ambient organization is a refusal, never a silent rebind."""

    existing_org_id = get_current_organization_id()
    if existing_org_id is None:
        return
    try:
        normalized_existing = UUID(existing_org_id)
    except (TypeError, ValueError, AttributeError) as exc:
        raise TenantDatabaseUnitError("existing organization context is not a UUID") from exc
    if normalized_existing != normalized_org_id:
        raise TenantDatabaseUnitError(
            "existing organization context belongs to another organization"
        )


def announce_organization_bind(*, connection, value: str | None) -> None:
    """Record a bind that a RAW writer already made on ``connection``.

    THE RAW WRITERS ARE THE WORKER SUBSTRATE, and they may not route through
    :func:`bind_organization_session`. That function returns early when
    ``TENANT_RLS_ENABLED`` is off, and this product ships the flag off in a
    deployment that turns policies on at the database first; a write-through would
    then UNBIND every worker path under the default configuration. So the
    substrate keeps its own ``set_config('app.org_id', %s, true)`` and ANNOUNCES
    it here. ``tenancy.rls`` still owns the record; this adds no second
    ``app.org_id`` writer.

    ANNOUNCE WHAT THE STATEMENT RETURNED, NEVER WHAT IT REQUESTED. The substrate's
    bind is conditional: inside a ``MATERIALIZED`` CTE it sets the GUC only when
    no scope exists and CONFIRMS an existing one otherwise, behind a ``WHERE``
    that admits only a NULL or an EQUAL scope. A CONFLICTING scope makes such a
    statement return ZERO ROWS and bind nothing. A caller that announced its
    REQUEST there would record a bind whose GUC holds a DIFFERENT organization --
    the one direction this instrument may not err in. So the caller reads the
    scope its statement RETURNED and passes it here, and passes ``None`` when the
    statement returned no row.

    NEVER RAISES, for the reason the publication itself never raises: this is
    bookkeeping for an observability instrument, and its callers' control flow
    means "the GUC is bound". ``task_outbox/celery.py`` raises on a ``False`` from
    the binder, and ``task_outbox/claim.py`` treats ``None`` as a normal
    fail-closed miss, so a raise from here must not reach either. Fail toward
    "unbound": the tripwire then over-reports, which is the required direction.

    ``connection`` and ``value`` are both KEYWORD-REQUIRED on purpose, so a
    swapped argument is visible where it is written.
    """

    # ``tenancy.rls`` owns the bind record and publishes it from one private
    # function; there is no public announcer in this build. Reaching for that
    # function rather than re-implementing the record is deliberate: two
    # bookkeepers of one instrument is exactly how the tripwire starts lying.
    # ``task_outbox/tests/test_tenant_units.py`` pins the behaviour, and the day
    # ``tenancy.rls`` exports a public ``announce_organization_bind`` this import
    # becomes a one-line change.
    try:
        _publish_organization_bind(connection, "" if value is None else value)
    except Exception:  # noqa: BLE001 - a report must never fail the work it describes
        clear_organization_bind_record(connection)


@contextmanager
def tenant_database_unit(organization_id: UUID | str, *, using: str) -> Iterator[UUID]:
    """Open one short, fail-closed tenant-scoped database unit.

    Streaming response generators and long-running workers execute after the
    request transaction has ended. Each database interaction on those paths must
    therefore enter this context independently; callers must never hold the
    yielded unit open while waiting for a provider, model, or network stream.

    The canonical :func:`bind_organization_session` call is the first application
    SQL inside the transaction. Both the context variable and the
    transaction-local bind are cleared on exit. A malformed organization, unknown
    database alias, conflicting existing context, bind failure, or cleanup
    failure is rejected rather than allowing an unscoped database operation.

    THE AMBIENT CONTEXT IS CLEARED ON EXIT, NOT RESTORED. That is the source's
    ruling and it is load-bearing in both directions: a caller that already holds
    its own ambient organization must not open one of these directly (the
    same-organization guard does not trip, so the ambient one would be destroyed
    by the first unit), and a caller between units of a long body wants
    :func:`tenant_database_unit_if_unbound`, which restores instead.
    """

    normalized_org_id = _normalize_organization_id(organization_id)
    alias = _require_requested_alias(using)
    _refuse_conflicting_ambient_context(normalized_org_id)

    set_current_organization_id(normalized_org_id)
    try:
        with transaction.atomic(using=alias):
            if not bind_organization_session(str(normalized_org_id), using=alias):
                raise TenantDatabaseBindFailed("organization database bind failed")
            body_failed = False
            try:
                yield normalized_org_id
            except BaseException:
                body_failed = True
                raise
            finally:
                if not bind_organization_session(None, using=alias):
                    transaction.set_rollback(True, using=alias)
                    if not body_failed:
                        raise TenantDatabaseUnitError("organization database cleanup failed")
    finally:
        clear_current_organization()


def _read_organization_session_value(connection) -> str:
    """The physical ``app.org_id`` ``connection`` carries right now, as ``""``.

    READ, NEVER WRITTEN. It is not a second authority: the value it returns is
    handed back to :func:`bind_organization_session`, which stays the sole
    ``set_config`` writer.

    WHY A READ RATHER THAN THE BIND RECORD. The caller reaches this only when
    :func:`organization_bind_is_live` is FALSE, and :func:`organization_bind_value`
    answers ``None`` in exactly that case, so the record cannot say what the
    connection actually holds. A savepoint release is the documented way a
    physical value outlives its record, and restoring from the record would then
    clear a value this helper never set.

    ``None`` is accepted and answers ``""``: the caller may hold no connection
    because the alias is not configured, and the unit then refuses before any
    value could need restoring.

    FAILS CLOSED. A read that does not complete raises in the seam's own type
    rather than reporting ``""``, because ``""`` would authorise the exit to
    clear a value that may not be empty.
    """

    if connection is None or getattr(connection, "vendor", None) != "postgresql":
        return ""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('app.org_id', true)")
            row = cursor.fetchone()
    except Exception as exc:
        raise TenantDatabaseUnitError(
            "the connection's organization bind could not be read"
        ) from exc
    return str(row[0]) if row and row[0] else ""


@contextmanager
def tenant_database_unit_if_unbound(
    organization_id: UUID | str, *, using: str
) -> Iterator[UUID]:
    """Use a caller-owned matching bind, or open one short database unit.

    THE LEG IS DECIDED BY THE CONNECTION, NEVER BY THE AMBIENT CONTEXT. The
    organization context variable is application state; a live ``app.org_id``
    bind is database state, and the two are set at different moments. The request
    middleware sets the variable in ``process_request`` and binds the GUC as the
    first statement of a LATER ``transaction.atomic``, so a matching variable is
    NOT proof that this connection carries a bind. Treating it as proof took the
    passthrough leg, bound nothing, and ran the body unbound -- which under a
    non-owner role reads zero rows, silently.

    So this helper asks :func:`organization_bind_is_live` and
    :func:`organization_bind_value` instead:

    * a live bind naming ``organization_id`` -- pass through, bind nothing, and
      set the ambient organization for the body when none is set (restored on
      exit);
    * a live bind naming ANOTHER organization -- refuse, because that is a
      conflict and not a gap;
    * no live bind, with or without an ambient context -- open one short unit.

    TWO INVARIANTS. The caller's ambient organization is RESTORED on exit, both
    the id and the cached object, never merely cleared; and the connection's
    ``app.org_id`` on exit equals the value it held on entry: the unit's own exit
    writes an empty string, so the bind branch reads the prior value and restores
    it.

    Callers must keep this context around database work only. They must exit it
    before provider, model, network, or streaming waits.
    """

    normalized_org_id = _normalize_organization_id(organization_id)
    alias = _require_requested_alias(using)
    _refuse_conflicting_ambient_context(normalized_org_id)

    connection = connections[alias]

    if organization_bind_is_live(connection):
        live_org_id = organization_bind_value(connection)
        if live_org_id == str(normalized_org_id):
            if get_current_organization_id() is None:
                with organization_scope(organization_id=normalized_org_id):
                    yield normalized_org_id
                return
            yield normalized_org_id
            return
        raise TenantDatabaseUnitError(
            "a live bind on this connection names another organization"
        )

    prior_bind = _read_organization_session_value(connection)
    with organization_scope(organization_id=normalized_org_id):
        with tenant_database_unit(normalized_org_id, using=alias) as bound_org_id:
            yield bound_org_id
    if prior_bind:
        # The unit's exit wrote an empty string. Restore the value it found, and
        # clear the record again: the connection carried NO live bind on entry,
        # so republishing one would claim a scope this helper never proved -- and
        # would refuse a later caller naming a different organization.
        bind_organization_session(prior_bind, using=alias)
        clear_organization_bind_record(connection)


def organization_identity(organization: Any) -> str:
    """Return the canonical UUID string for ``organization``, or refuse.

    Accepts a model instance (``.pk``) or a raw identifier. A ``None``, an empty
    string and a whitespace-only string are refused. Each would stringify to an
    empty ``app.org_id`` that no fail-closed policy matches.
    """

    raw_identity = str(getattr(organization, "pk", None) or organization or "").strip()
    if not raw_identity:
        raise TenantDatabaseUnitError(
            "an organization is required to bind app.org_id; a missing "
            "organization must never be written as an empty bind"
        )
    try:
        return str(UUID(raw_identity))
    except (AttributeError, TypeError, ValueError) as exc:
        raise TenantDatabaseUnitError("organization must be a UUID") from exc


@contextmanager
def bound_organization_leg(
    organization: Any,
    *,
    using: str | None = None,
    restore_previous_live_bind: bool = False,
) -> Iterator[str]:
    """Yield the alias bound to ``organization`` for one database leg.

    THE FOUR CALLER STATES, ONE LEG. A leaf read is reached from several callers:
    some own a bound request scope, some own a plain ``transaction.atomic``, and
    some own nothing. This leg serves all of them without changing what it found.

    * A live bind naming THIS organization: yield and open nothing. The caller's
      scope already covers the work.
    * A live bind naming ANOTHER organization: refuse. That is residency
      confusion, and fail closed is the only safe answer.
    * A live bind naming ANOTHER organization with ``restore_previous_live_bind``
      set AND a readable previous identity: the ONE GOVERNED CROSSING. Bind the
      caller's organization for the leg, yield, and RE-BIND the previous identity
      in ``finally`` -- restore, not clear, because the caller's transaction
      continues after this leg and its later statements must read under the
      caller's own organization again. A restore that fails CLEARS the session
      and raises: fail toward unbound, never toward a wrong tenant. A flag set
      with NO readable previous identity still refuses, and the default (flag
      unset) keeps the refusal, so no caller that does not name the crossing
      changes behaviour.
    * An open atomic with no live bind: bind inside it, then CLEAR the bind on
      exit. A bind left behind here would stay live for every later statement of
      a transaction this leg does not own, and a later binder for a different
      organization would refuse a live mismatch.
    * No open atomic: open one and bind. A transaction-local bind is discarded in
      autocommit, so the leg must own a transaction.

    The connection is left no worse than it was found: every leg binds the
    caller's own organization, no leg replaces a bind it did not set except the
    governed crossing, and that crossing restores the exact previous identity.

    KEEP THIS CONTEXT AROUND DATABASE WORK ONLY. Never hold it across a provider,
    model, network, or streaming wait: the leg opens a transaction when the
    caller owns none, so holding it would pin a pooled backend for the wait.
    """

    alias = using or current_tenant_db_alias()
    if not isinstance(alias, str) or not alias.strip():
        raise TenantDatabaseUnitError("using must name a configured database alias")

    identity = organization_identity(organization)
    connection = connections[alias]

    if organization_bind_is_live(connection):
        live_identity = str(getattr(connection, ORG_BIND_RECORD_ATTR, "") or "")
        if live_identity == identity:
            # THE BIND IS THE AMBIENT SCOPE FOR THIS LEG, AND BOTH MUST AGREE.
            # ``tenancy.rls`` binds the GUC on the connection;
            # ``tenancy.scoping``'s managers read the ambient organization
            # CONTEXTVAR. With scoped managers enabled (this product's default) a
            # leg that bound only the GUC would see ``objects`` return ``.none()``
            # for the very organization it just bound -- and an ``update_or_create``
            # through that manager then inserts a row that collides with the one it
            # could not see. So the leg publishes the ambient organization for its
            # own duration and RESTORES what it found, which is the same
            # restore-not-clear rule the crossing uses.
            with organization_scope(organization_id=identity):
                yield alias
            return
        if not restore_previous_live_bind:
            raise TenantDatabaseUnitError(
                "a different organization is already bound on this connection; "
                "refusing to bind the Command Center leg (fail closed)"
            )
        previous_identity = organization_bind_value(connection)
        if previous_identity is None:
            # THE CONFUSION CASE: the bind reads live but its identity does not
            # read back, so there is nothing to restore the connection to. The
            # crossing must not run half-governed.
            raise TenantDatabaseUnitError(
                "a different organization is already bound on this connection "
                "and its identity cannot be read back; refusing the governed "
                "crossing of the Command Center leg (fail closed)"
            )
        if not bind_organization_session(identity, using=alias):
            raise TenantDatabaseUnitError(
                "refusing to run Command Center tenant work with app.org_id "
                f"unset: the bind failed for organization {identity!r} on "
                f"alias {alias!r}"
            )
        try:
            with organization_scope(organization_id=identity):
                yield alias
        finally:
            if not bind_organization_session(previous_identity, using=alias):
                clear_organization_session(using=alias)
                raise TenantDatabaseUnitError(
                    "failed to restore the previous organization "
                    f"{previous_identity!r} after binding {identity!r} on alias "
                    f"{alias!r}; the bind is cleared (fail toward unbound, "
                    "never toward a wrong tenant)"
                )
        return

    if connection.in_atomic_block:
        if not bind_organization_session(identity, using=alias):
            raise TenantDatabaseUnitError(
                "refusing to run Command Center tenant work with app.org_id "
                f"unset: the bind failed for organization {identity!r} on "
                f"alias {alias!r}"
            )
        with organization_scope(organization_id=identity):
            try:
                yield alias
            finally:
                clear_organization_session(using=alias)
        return

    with transaction.atomic(using=alias):
        if not bind_organization_session(identity, using=alias):
            raise TenantDatabaseUnitError(
                "refusing to run Command Center tenant work with app.org_id "
                f"unset: the bind failed for organization {identity!r} on "
                f"alias {alias!r}"
            )
        with organization_scope(organization_id=identity):
            yield alias


@contextmanager
def bound_organization_leg_for_read(organization: Any, queryset: Any) -> Iterator[None]:
    """Bind only when ``queryset`` is a real database read.

    A read helper may take its repository by injection, and a unit test injects a
    mock whose ``filter`` returns a bare ``Mock``. That read issues NO SQL, so
    there is nothing to bind -- and binding anyway would open a transaction the
    test framework forbids, or name an organization the mock never had. A real
    ``QuerySet`` takes the full leg.
    """

    if isinstance(queryset, QuerySet):
        with bound_organization_leg(organization):
            yield
        return
    yield
