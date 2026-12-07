"""The organization bind this app's reads and supported writes run under.

WHY THIS MODULE EXISTS IN THE APP
---------------------------------
The source tree reaches ``command_center.tenant_binding.bound_organization_leg``
for profile reads and ``tenancy.rls.tenant_database_unit_if_unbound`` for
supported writes. Neither is usable from here:

* ``command_center.tenant_binding`` imports ``tenancy.tiers`` and
  ``tenancy.rls.TenantDatabaseUnitError``, and this tree's ``tenancy`` publishes
  neither -- importing that module raises at import time, so a Context Profile
  read would fail before reaching a query.
* ``tenancy.rls`` publishes the GUC primitives (``organization_bind_is_live``,
  ``organization_bind_value``, ``bind_organization_session``) but no unit
  helper.

The two behaviours are therefore ported here, over the primitives that DO exist,
plus ``tenancy.context.organization_scope`` for ambient restore. When ``tenancy``
grows the published helpers, this module is the single call site pair to
repoint: ``selectors`` and ``provisioning``/``brain_style_limits`` import them
from here and nowhere else.

THE SAME TWO RULES AS THE SOURCE
--------------------------------
* ``bound_organization_leg`` — one read leg. A live bind naming this
  organization passes through and opens nothing; a live bind naming ANOTHER
  organization refuses (that is residency confusion, not a gap); no live bind
  opens one short transaction, binds, and CLEARS the bind on exit so a
  transaction it does not own is left exactly as it was found.
* ``tenant_database_unit_if_unbound`` — one leaf unit for a writer. A live
  matching bind is a passthrough; a conflicting live bind or a conflicting
  ambient context refuses; otherwise it opens its own unit and restores the
  prior bind on exit.

WHY THE DECISION IS KEYED ON THE CONNECTION, NOT THE CONTEXTVAR
---------------------------------------------------------------
The ambient organization context is application state; a live ``app.org_id`` is
database state, and the two are written at different moments. A context-keyed
binder passes through on a connection that carries no bind, which under a
fail-closed policy reads zero rows silently. Both helpers ask the connection.

WHAT THIS PORT DOES NOT CARRY OVER
----------------------------------
The source's leg has a fifth state -- an opt-in "governed crossing" that binds a
different organization inside a caller's foreign bind and restores it. No caller
in this app asks for it, so it is not ported; asking for it is unrepresentable
rather than silently ignored. ``tenancy.rls`` in this tree also keeps the
ADVISORY policy (unbound reads pass through), so the bind is isolation for the
day a strict per-table policy lands -- see ``AGENTS.md``.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator
from uuid import UUID

from django.db import connections, transaction

from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import get_current_organization_id, organization_scope
from tenancy.rls import (
    bind_organization_session,
    organization_bind_is_live,
    organization_bind_value,
)


class TenantScopeError(RuntimeError):
    """A tenant scope could not be established, or conflicts with this one.

    The local equivalent of ``tenancy.rls.TenantDatabaseUnitError``, which this
    tree does not define. One class for both refusals on purpose: a caller
    either has a scope for the organization it asked for or does not, and every
    caller here lets it propagate rather than degrading to an unbounded read.
    """


def organization_identity(organization: Any) -> str:
    """The UUID text of ``organization``, refusing anything that is not one.

    ``None``, a blank string and a saved-but-not-yet-persisted object all
    refuse: a bind keyed on an empty value is indistinguishable from an unbind
    and would make every later read in the transaction match nothing.
    """

    raw = getattr(organization, "pk", organization)
    try:
        return str(UUID(str(raw)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise TenantScopeError("organization is not persisted") from exc


@contextmanager
def bound_organization_leg(organization: Any) -> Iterator[str]:
    """Yield the database alias bound to ``organization`` for one read leg.

    See the module docstring for the three legs. The yielded alias is the
    caller's own tenant alias, never ``None``, so a statement issued outside the
    ``with`` cannot accidentally keep a bind this leg was supposed to release.
    """

    identity = organization_identity(organization)
    alias = current_tenant_db_alias()
    if not isinstance(alias, str) or not alias.strip():  # pragma: no cover - guarded by config
        raise TenantScopeError("using must name a configured database alias")
    connection = connections[alias]

    if organization_bind_is_live(connection):
        if organization_bind_value(connection) == identity:
            yield alias
            return
        raise TenantScopeError(
            "a different organization is already bound on this connection; "
            "refusing the Context Profile leg (fail closed)"
        )

    with transaction.atomic(using=alias):
        if not bind_organization_session(identity, using=alias):
            raise TenantScopeError(
                "refusing to run a Context Profile read with the RLS bind unset"
            )
        try:
            yield alias
        finally:
            # A bind this leg opened must not outlive it: the caller's
            # transaction continues afterwards, and a later binder for another
            # organization refuses a live mismatch. Clearing restores the state
            # the leg found (no live bind).
            bind_organization_session(None, using=alias)


@contextmanager
def tenant_database_unit_if_unbound(
    organization_id: Any,
    *,
    using: str,
) -> Iterator[str]:
    """Use a caller-owned matching bind, or open one short database unit.

    The writer-side counterpart. ``provisioning.context_profile_write_unit``
    wraps its advisory mutex and row locks in this unit, so the serialized
    administrative write runs under the tenant it names.

    Two invariants, both from the source: the caller's ambient organization is
    RESTORED on exit (not merely cleared), and the connection's ``app.org_id``
    on exit equals the value it held on entry.
    """

    try:
        identity = str(UUID(str(organization_id)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise TenantScopeError("organization_id must be a UUID") from exc

    existing = get_current_organization_id()
    if existing is not None:
        try:
            normalized_existing = str(UUID(str(existing)))
        except (TypeError, ValueError, AttributeError) as exc:
            raise TenantScopeError("existing organization context is not a UUID") from exc
        if normalized_existing != identity:
            raise TenantScopeError(
                "existing organization context belongs to another organization"
            )

    connection = connections[using]
    if organization_bind_is_live(connection):
        live_identity = organization_bind_value(connection)
        if live_identity == identity:
            if existing is None:
                with organization_scope(organization_id=identity):
                    yield using
                return
            yield using
            return
        raise TenantScopeError(
            "a live bind on this connection names another organization"
        )

    prior_bind = organization_bind_value(connection)
    with transaction.atomic(using=using):
        if not bind_organization_session(identity, using=using):
            raise TenantScopeError(
                "refusing to run a Context Profile write with the RLS bind unset"
            )
        try:
            with organization_scope(organization_id=identity):
                yield using
        finally:
            # Restore, never merely clear: the source measured a
            # contextvar-only exit destroying an enclosing caller's bind for the
            # rest of its transaction.
            bind_organization_session(prior_bind, using=using)
