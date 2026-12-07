"""PostgreSQL row-level security primitives: the ``app.org_id`` bind.

Ported from ``backend/tenancy/rls.py`` (source tree), narrowed to a single
shared database. What survives is exactly the part that is load-bearing for
tenant isolation, and it survives because each piece answers a failure that was
measured rather than imagined:

THE GUC IS TRANSACTION-LOCAL AND IS WRITTEN BY ONE FUNCTION.
    ``SELECT set_config('app.org_id', %s, true)`` is the only write of that
    setting in this tree. ``is_local=true`` is the whole control: it resets when
    the transaction ends, so a pooled connection cannot carry one tenant's
    identity into another tenant's request. ``using`` is KEYWORD-REQUIRED and
    has no default, because a defaulted alias is how the source shipped a bind
    onto the shared connection in autocommit, where ``is_local=true`` discarded
    it immediately.

THE BIND IS ANNOUNCED, AND THE ANNOUNCEMENT IS SEPARATE FROM THE GUC.
    ``organization_bind_is_live`` / ``organization_bind_value`` answer "is this
    connection bound right now, and to whom" WITHOUT issuing a statement. They
    are reads, and every authorization path may ask them. The record they read
    is Python state plus a ``run_on_commit`` sentinel, so an unbound read can
    never be mistaken for a bound one.

THE POLICY IS ADVISORY (FAIL-OPEN WHEN UNBOUND), AS IN THE SOURCE'S FIRST RLS
MIGRATION.
    ``RLS_POLICY_USING`` scopes rows to ``app.org_id`` when it is set and lets
    everything through when it is not. That is a deliberate intermediate
    posture: every authenticated request is bound by
    ``tenancy.middleware.TenantContextMiddleware`` before the view runs, so a
    mis-scoped query inside a request cannot reach another tenant, while the
    pre-auth paths (sign-in) that must read a profile with no organization yet
    are not silently emptied. The fail-closed variant of the same predicate is
    one string away and is a later slice, not this one -- it requires every
    unbound read on every path to be proven, and the source spent several
    migrations getting there.

NOTE ON THE OWNER EXEMPTION: PostgreSQL exempts a table's owner from its own
policies unless ``FORCE ROW LEVEL SECURITY`` is set, and Django creates tables
as the connecting role. So enforcement on this build is real only once the
application connects as a non-owner role (or the tables are FORCE'd). The test
suite proves the policy by running as a non-owner probe role rather than
pretending the default connection measures it.
"""

from __future__ import annotations

import logging
import re

from contextlib import contextmanager
from uuid import UUID

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, connections, models, transaction

from tenancy.context import (
    clear_current_organization,
    get_current_organization_id,
    organization_scope,
    set_current_organization_id,
)

logger = logging.getLogger(__name__)

#: The one organization predicate. Whitespace-insensitive reading of
#: ``current_setting(..., true)`` (which raises nothing and returns NULL when
#: the setting was never made) is deliberate: NULL and '' both mean unbound.
RLS_POLICY_USING = (
    "organization_id::text = current_setting('app.org_id', true) "
    "OR current_setting('app.org_id', true) IS NULL "
    "OR current_setting('app.org_id', true) = ''"
)

#: The suffix every generated tenant policy carries. The name is the contract
#: the drift guard and the test preflight both match on, so it is built in one
#: place.
RLS_POLICY_SUFFIX = "_tenant_isolation"

#: Streaming responses produce their body AFTER the request-level atomic has
#: committed, so a transaction-local GUC is already gone by the time the body
#: runs. Those routes are excluded from the whole-request bind and rely on
#: explicit queryset scoping instead. Matched on a documented PATH suffix
#: contract because the view function is not identifiable before dispatch.
RLS_TXN_EXEMPT_PATH_SUFFIXES: tuple[str, ...] = (
    "-stream/",
    "/stream/",
    "/thumbnail/",
    "/hard-copy/",
)

_FORMAT_SUFFIX_RE = re.compile(r"\.[a-z0-9]+/$")


def is_rls_txn_exempt_path(path: str) -> bool:
    """Whether ``path`` is a documented streaming route (DRF format suffix tolerated)."""
    normalized = "/" + str(path or "").strip("/") + "/"
    if normalized == "//":
        normalized = "/"
    stripped = _FORMAT_SUFFIX_RE.sub("/", normalized)
    return any(stripped.endswith(suffix) for suffix in RLS_TXN_EXEMPT_PATH_SUFFIXES)


def rls_enabled() -> bool:
    return bool(getattr(settings, "TENANT_RLS_ENABLED", False))


# ---------------------------------------------------------------------------
# The bind record: Python state on the connection, plus a liveness sentinel.
# ---------------------------------------------------------------------------

#: Attribute holding the organization id a transaction bound on this connection.
ORG_BIND_RECORD_ATTR = "_binah_org_bind_record"

#: Attribute holding the ``run_on_commit`` entry object this record's OWN
#: publication registered. A savepoint rollback removes that entry (and only
#: that one), so requiring its presence stops an earlier bind's sentinel from
#: vouching for a record whose own entry is gone.
_ORG_BIND_OWN_ENTRY_ATTR = "_binah_org_bind_own_entry"


def _bind_liveness_sentinel() -> None:
    """Does nothing. Its PRESENCE in ``run_on_commit`` is the entire signal.

    Django discards pending ``on_commit`` hooks on both exits -- a commit runs
    and clears them, a rollback throws them away -- so the sentinel's absence is
    a reliable "that transaction is over" for a reader that cannot observe the
    transaction boundary directly. An ``execute_wrapper`` cannot: ``Atomic``
    clears and re-sets ``in_atomic_block`` with no statement in between, and
    PostgreSQL's ``BEGIN`` is issued by the driver rather than through a cursor.
    """


def clear_organization_bind_record(connection) -> None:
    """Forget any bind published on ``connection``.

    This module owns the record; readers ask here rather than writing it.
    """

    setattr(connection, ORG_BIND_RECORD_ATTR, None)
    setattr(connection, _ORG_BIND_OWN_ENTRY_ATTR, None)


def _appended_sentinel_sids(connection, entries_before: int):
    """The savepoint-id set of the sentinel entry ``on_commit`` just appended.

    ``BaseDatabaseWrapper.on_commit`` appends ``(set(savepoint_ids), func,
    robust)`` only inside an atomic block; in autocommit it runs the sentinel at
    once and appends nothing. So the reference is taken only when the list grew
    by exactly one entry AND that entry is this sentinel -- a blind
    ``run_on_commit[-1]`` could name an unrelated hook and fail open.
    """

    entries = getattr(connection, "run_on_commit", None) or ()
    if len(entries) == entries_before + 1 and len(entries[-1]) > 1:
        if entries[-1][1] is _bind_liveness_sentinel:
            return entries[-1][0]
    return None


def _publish_organization_bind(connection, value: str) -> None:
    """Record that THIS transaction bound a non-empty ``app.org_id``.

    NEVER RAISES, and that is a correctness property rather than tidiness. The
    caller's return value means "the GUC is bound", and
    ``bind_organization_session`` documents a ``False`` so a caller can refuse to
    run the view -- so bookkeeping failure here must never produce that word.
    ``on_commit`` raises ``TransactionManagementError`` when there is no atomic
    block and autocommit is off, which is reachable from any caller that
    disabled autocommit outside an atomic.

    Empty is not bound: an empty ``app.org_id`` matches no row under the
    fail-closed predicate, so a statement after such a call must read unbound.
    """

    try:
        if not value:
            clear_organization_bind_record(connection)
            return
        # A same-organization bind while the record is live KEEPS the existing
        # own entry. Decided BEFORE the append, so the new entry cannot vouch
        # for itself: moving the reference to a nested entry would make the
        # enclosing bind read unbound once that nested savepoint is released.
        keep_own_entry = (
            getattr(connection, ORG_BIND_RECORD_ATTR, None) == value
            and organization_bind_is_live(connection)
        )
        entries_before = len(getattr(connection, "run_on_commit", None) or ())
        setattr(connection, ORG_BIND_RECORD_ATTR, value)
        # Register on the connection already in hand. ``transaction.on_commit``
        # is only ``get_connection(using).on_commit(...)``, so passing an alias
        # would route back through the global registry to re-find this object.
        connection.on_commit(_bind_liveness_sentinel)
        if not keep_own_entry:
            setattr(
                connection,
                _ORG_BIND_OWN_ENTRY_ATTR,
                _appended_sentinel_sids(connection, entries_before),
            )
    except Exception:
        # Fail toward "unbound": a reader then under-reports rather than
        # reporting a bind that is not there.
        clear_organization_bind_record(connection)
        logger.warning(
            "Failed to publish the app.org_id bind record; the RLS bind itself "
            "is unaffected and readers will treat this connection as unbound",
            exc_info=True,
        )


def organization_bind_is_live(connection) -> bool:
    """Whether a bind published on ``connection`` still belongs to an open txn.

    THE SENTINEL ALONE IS NOT ENOUGH, AND MATCHING ON IT ALONE IS FAIL-OPEN.
    ``_publish_organization_bind`` registers the sentinel inside whatever atomic
    block is open and Django snapshots the open savepoint ids beside it. Two
    things then leave a sentinel behind after its transaction unit is over:

    * ``savepoint_commit`` (a RELEASE) never touches ``run_on_commit`` -- Django
      only rewrites it on rollback -- so a cleanly released sibling unit's
      sentinel survives for the enclosing transaction; and
    * the exit unbind can fail on a transaction an earlier ``IntegrityError``
      already broke, so the record was never cleared.

    A predicate keyed on the sentinel alone therefore reads a discarded bind as
    live, and a caller's no-op leg yields WITHOUT BINDING. A third way is worse
    and was measured in the source: after an earlier cleared bind, a rolled-back
    NESTED bind read live while ``app.org_id`` held the OUTER organization -- a
    caller for Y passing through on a connection bound to X.

    So the record carries its OWN entry, and that exact entry must still be
    present; and every savepoint id recorded beside the sentinel must still be
    open. That is True for a genuinely nested unit (its own savepoint is still
    in ``savepoint_ids`` while it runs) and False once a savepoint is released,
    which is exactly the sibling case. Deliberately NOT keyed on atomic depth or
    re-registration: the nesting no-op leg is load-bearing (an inner bind writes
    an empty ``app.org_id`` on exit and destroys the enclosing bind), and a
    depth-keyed predicate would turn that no-op into a bind.
    """

    if getattr(connection, ORG_BIND_RECORD_ATTR, None) is None:
        return False
    own_entry = getattr(connection, _ORG_BIND_OWN_ENTRY_ATTR, None)
    if own_entry is None:
        return False
    open_savepoints = getattr(connection, "savepoint_ids", None) or ()
    own_entry_present = False
    vouched = False
    for entry in getattr(connection, "run_on_commit", ()) or ():
        # (sids, func) on older Django, (sids, func, robust) on 4.2+.
        if len(entry) > 1 and entry[1] is _bind_liveness_sentinel:
            if entry[0] is own_entry:
                own_entry_present = True
            recorded_sids = entry[0] or ()
            if all(sid in open_savepoints for sid in recorded_sids):
                vouched = True
    return own_entry_present and vouched


def organization_bind_value(connection) -> str | None:
    """The organization a LIVE bind holds on ``connection``, else ``None``.

    Delegates to ``organization_bind_is_live`` rather than duplicating the rule:
    the record attribute alone is NOT the answer, because it survives a
    transaction whose sentinel was discarded. Empty reads as absent, matching
    ``_publish_organization_bind``.
    """

    if not organization_bind_is_live(connection):
        return None
    value = getattr(connection, ORG_BIND_RECORD_ATTR, None)
    return str(value) if value else None


# ---------------------------------------------------------------------------
# The single GUC writer.
# ---------------------------------------------------------------------------


def _set_organization_session(value: str, *, using: str) -> bool:
    """Issue the single authority-owned transaction-local RLS GUC write."""

    connection = connections[using]
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('app.org_id', %s, true)", [value])
    except Exception:
        logger.warning(
            "Failed to bind app.org_id session variable (using=%s)",
            using,
            exc_info=True,
        )
        # THE GUC STATE IS NOW UNKNOWN. Clear the record so a later liveness
        # check cannot read a bind that is not there. This must run even when
        # THE failing caller is an exit unbind: a transaction an earlier
        # IntegrityError broke refuses the set_config, and publication clears
        # the record only on a successful one. Fail toward unbound.
        clear_organization_bind_record(connection)
        return False
    # OUTSIDE the try on purpose: the returned value must depend on the
    # ``cursor.execute`` and on nothing else.
    _publish_organization_bind(connection, value)
    return True


def bind_organization_session(org_id: str | None, *, using: str) -> bool:
    """Bind ``app.org_id`` for the current transaction on ``using``.

    Returns ``True`` when the GUC was set (or when RLS is disabled and there is
    nothing to bind) and ``False`` when ``set_config`` raised. The failure is
    REPORTED rather than swallowed, so a caller can refuse to run the view under
    the false belief that RLS is bound -- an unbound view under a fail-closed
    policy would return zero rows silently.

    ``using`` is KEYWORD-REQUIRED and has no default. A defaulted alias is how
    the source issued the GUC on the shared connection in autocommit while the
    request transacted on a tenant connection, where ``is_local=true`` discarded
    it immediately. Removing the default makes the omission unrepresentable.
    """

    if not rls_enabled():
        return True
    return _set_organization_session(str(org_id or ""), using=using)


def clear_organization_session(*, using: str) -> None:
    bind_organization_session(None, using=using)


# ---------------------------------------------------------------------------
# DDL: the policy itself, and the table universe it applies to.
# ---------------------------------------------------------------------------


def rls_policy_name(table_name: str) -> str:
    return f"{table_name}{RLS_POLICY_SUFFIX}"


def build_enable_rls_sql(table_name: str) -> str:
    """Idempotent ENABLE + policy (re)creation for one table.

    ``DROP POLICY IF EXISTS`` before ``CREATE`` is what makes a re-run converge
    instead of raising ``duplicate_object``, and it is also how a predicate
    change lands.
    """

    policy = rls_policy_name(table_name)
    return (
        f'ALTER TABLE "{table_name}" ENABLE ROW LEVEL SECURITY;\n'
        f'DROP POLICY IF EXISTS "{policy}" ON "{table_name}";\n'
        f'CREATE POLICY "{policy}" ON "{table_name}"\n'
        f"  USING ({RLS_POLICY_USING});"
    )


def build_disable_rls_sql(table_name: str) -> str:
    policy = rls_policy_name(table_name)
    return (
        f'DROP POLICY IF EXISTS "{policy}" ON "{table_name}";\n'
        f'ALTER TABLE "{table_name}" DISABLE ROW LEVEL SECURITY;'
    )


def model_has_organization_fk(model: type[models.Model]) -> bool:
    """Whether ``model`` carries its OWN ``organization`` FK to ``users.Organization``.

    Structural, not name-based: the field must be a ForeignKey targeting
    ``users.organization``. A model that reaches an organization through a
    parent hop is a different (parent-join) policy shape and is not admitted
    here; adding it silently as a direct table would generate a policy that
    references a column the table does not have.
    """

    for field in model._meta.local_fields:
        if field.name != "organization" or not isinstance(field, models.ForeignKey):
            continue
        related = field.related_model
        if related is not None and related._meta.label_lower == "users.organization":
            return True
    return False


def iter_organization_scoped_tables(apps) -> list[str]:
    """Every table that carries its own organization column, sorted."""

    tables: list[str] = []
    seen: set[str] = set()
    for model in apps.get_models():
        if model._meta.abstract or model._meta.proxy:
            continue
        if not model._meta.managed:
            continue
        if not model_has_organization_fk(model):
            continue
        table = str(model._meta.db_table)
        if table in seen:
            continue
        seen.add(table)
        tables.append(table)
    return sorted(tables)


# ---------------------------------------------------------------------------
# Short tenant-scoped database units.
#
# A streaming response body, a worker task and a management command all run
# OUTSIDE a request transaction. Each database interaction on those paths must
# enter its own short unit: open a transaction, write the GUC as the first
# statement, and clear the ambient organization on exit. A caller must never
# hold one of these open across a provider, model or network wait.
# ---------------------------------------------------------------------------


class TenantDatabaseUnitError(RuntimeError):
    """A tenant-scoped database unit could not be established or cleaned up.

    Raised rather than degrades: a unit that runs unbound is exactly the failure
    this module exists to remove, because under a fail-closed policy it reads
    zero rows silently and the caller reports "no data" instead of "no scope".
    """


class TenantDatabaseBindFailed(TenantDatabaseUnitError):
    """The ``app.org_id`` write itself failed inside an open unit."""


def _configured_connection(alias):
    """The connection for ``alias``, or ``None`` when this project does not configure it."""

    try:
        return connections[alias] if alias in connections.databases else None
    except Exception:  # pragma: no cover - defensive: a broken alias registry
        return None


def _read_organization_session_value(connection) -> str:
    """The PHYSICAL ``app.org_id`` on ``connection``, ignoring the bind record.

    Used only to restore what a nested unit found, so it reads PostgreSQL rather
    than the published record: the point is the value a clean exit is about to
    overwrite. Answers ``""`` on a non-Postgres backend, where there is no GUC.
    """

    if connection is None or connection.vendor != "postgresql":
        return ""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('app.org_id', true)")
            row = cursor.fetchone()
    except Exception:
        return ""
    return str(row[0] or "") if row else ""


def _normalized_organization_id(organization_id) -> str:
    try:
        return str(UUID(str(organization_id)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise TenantDatabaseUnitError("organization_id must be a UUID") from exc


def _require_matching_ambient_context(normalized_org_id: str) -> None:
    """Refuse a conflicting ambient organization before any database bind."""

    existing_org_id = get_current_organization_id()
    if existing_org_id is None:
        return
    if _normalized_organization_id(existing_org_id) != normalized_org_id:
        raise TenantDatabaseUnitError(
            "existing organization context belongs to another organization"
        )


@contextmanager
def tenant_database_unit(organization_id, *, using: str = DEFAULT_DB_ALIAS):
    """Open one short, fail-closed tenant-scoped database unit. Yields the org id.

    The canonical ``bind_organization_session`` call is the FIRST application SQL
    inside the transaction, and both the ambient organization and the
    transaction-local bind are cleared on exit.

    THE AMBIENT CONTEXT IS CLEARED on exit, not restored, which is why a caller
    that already holds one must use :func:`tenant_database_unit_if_unbound`
    instead: this unit would silently destroy the caller's scope and every later
    statement in that caller would run unscoped.
    """

    normalized_org_id = _normalized_organization_id(organization_id)
    if not isinstance(using, str) or not using.strip() or using not in connections.databases:
        raise TenantDatabaseUnitError("using must name a configured database alias")
    _require_matching_ambient_context(normalized_org_id)

    set_current_organization_id(normalized_org_id)
    try:
        with transaction.atomic(using=using):
            if not bind_organization_session(normalized_org_id, using=using):
                raise TenantDatabaseBindFailed("organization database bind failed")
            body_failed = False
            try:
                yield UUID(normalized_org_id)
            except BaseException:
                body_failed = True
                raise
            finally:
                if not bind_organization_session(None, using=using):
                    # The GUC could not be cleared. Roll the unit back and report
                    # it -- unless the body is already raising, in which case the
                    # caller's exception is the one worth keeping.
                    transaction.set_rollback(True, using=using)
                    if not body_failed:
                        raise TenantDatabaseUnitError(
                            "organization database cleanup failed"
                        )
    finally:
        clear_current_organization()


@contextmanager
def tenant_database_unit_if_unbound(organization_id, *, using: str = DEFAULT_DB_ALIAS):
    """Use a caller-owned matching bind, or open one short unit.

    THE LEG IS DECIDED BY THE CONNECTION, NEVER BY THE AMBIENT CONTEXT. The
    context variable is application state and a live ``app.org_id`` is database
    state, set at different moments: ``TenantContextMiddleware`` sets the
    variable in ``process_request`` and writes the GUC as the first statement of
    a LATER ``transaction.atomic``. Treating a matching variable as proof that
    the connection is bound took the passthrough leg, bound nothing, and ran the
    body unbound -- which under a non-owner role reads zero rows, silently.

    So this asks ``organization_bind_is_live``/``organization_bind_value``:

    * a live bind naming ``organization_id`` -> pass through, bind nothing, set
      the ambient organization for the body when none is set (restored on exit);
    * a live bind naming ANOTHER organization -> refuse: that is a conflict, not
      a gap;
    * no live bind, with or without an ambient context -> open one short unit.

    The caller's ambient organization is RESTORED on exit (both the id and the
    cached object), and the connection's ``app.org_id`` on exit equals the value
    it held on entry.
    """

    normalized_org_id = _normalized_organization_id(organization_id)
    _require_matching_ambient_context(normalized_org_id)

    connection = _configured_connection(using)
    if connection is not None and organization_bind_is_live(connection):
        live_org_id = organization_bind_value(connection)
        if live_org_id != normalized_org_id:
            raise TenantDatabaseUnitError(
                "a live bind on this connection names another organization"
            )
        if get_current_organization_id() is None:
            with organization_scope(organization_id=normalized_org_id):
                yield UUID(normalized_org_id)
            return
        yield UUID(normalized_org_id)
        return

    # No live bind. An ambient organization context is NOT a database scope.
    prior_bind = _read_organization_session_value(connection)
    with organization_scope(organization_id=normalized_org_id):
        with tenant_database_unit(normalized_org_id, using=using) as bound_org_id:
            yield bound_org_id
    if prior_bind:
        # The unit's exit wrote an empty string. Restore the value it found and
        # clear the record again: the connection carried NO live bind on entry,
        # so republishing one would claim a scope this helper never proved, and
        # would refuse a later caller naming a different organization.
        bind_organization_session(prior_bind, using=using)
        clear_organization_bind_record(connections[using])


def bind_organization_migration_session(organization_id, *, using: str = DEFAULT_DB_ALIAS) -> bool:
    """Bind a data migration that writes strict-RLS tenant rows.

    ``FORCE ROW LEVEL SECURITY`` tables enforce their policy regardless of the
    runtime ``TENANT_RLS_ENABLED`` flag, so a data migration that writes one must
    bind UNCONDITIONALLY on PostgreSQL -- while still routing the GUC write
    through this module, which is the only writer. The caller owns the enclosing
    migration transaction, and ``is_local=true`` keeps the value from leaking
    past it.
    """

    return _set_organization_session(str(organization_id), using=using)


def announce_organization_bind(*, connection, value: str | None) -> None:
    """Record a bind that a RAW writer already made on ``connection``.

    The worker substrate may issue its own ``set_config('app.org_id', ...)`` --
    it cannot route through :func:`bind_organization_session`, because that
    returns early when the flag is off and the flag defaults off, so a
    write-through would UNBIND every worker path in the default configuration.
    This module still owns the RECORD; the substrate only reports what its own
    statement did.

    ANNOUNCE WHAT THE STATEMENT RETURNED, NEVER WHAT IT REQUESTED. A conditional
    bind can return zero rows and bind nothing; announcing its REQUESTED value
    records a bind whose GUC holds a different organization -- the one direction
    this instrument may not err in, because a wrong-tenant bind read as "bound"
    hides a real exposure. Pass ``None`` when the statement returned no row.

    NEVER RAISES, for the same reason ``_publish_organization_bind`` does not:
    the caller's control flow means "the GUC is bound", so a raise from
    bookkeeping must not reach it. Fails toward "unbound".
    """

    _publish_organization_bind(connection, "" if value is None else str(value))


# ---------------------------------------------------------------------------
# Policy introspection.
#
# A drift guard reads the policy predicates PostgreSQL actually holds and asks
# one question: does an UNSET ``app.org_id`` still admit rows? That question is
# answered from the expression text, so a migration that quietly restored the
# advisory predicate behind a hardened one is caught rather than trusted.
# ---------------------------------------------------------------------------

_ORG_GUC_FAIL_OPEN_RE = re.compile(
    r"current_setting\s*\([^()]*app\.org_id[^()]*\)\s*(?:is\s+null|=\s*'')"
    r"|coalesce\s*\(\s*current_setting\s*\([^()]*app\.org_id[^()]*\)\s*,\s*''(?:::text)?\s*\)\s*=\s*''",
    re.IGNORECASE,
)


def policy_predicate_is_fail_open(*expressions: str | None) -> bool:
    """True when any policy expression still admits an UNSET ``app.org_id``."""

    for expression in expressions:
        if expression and _ORG_GUC_FAIL_OPEN_RE.search(str(expression)):
            return True
    return False
