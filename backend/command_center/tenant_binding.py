"""The Command Center tenant leg: one ``app.org_id`` bind for one database leg.

WHY THIS MODULE IS THE DOOR AND NOT A SECOND BINDER
---------------------------------------------------

A leaf read in this app is reached from callers in three different states: some
own a bound request scope, some own a plain ``transaction.atomic``, and some own
nothing at all. The leg that serves all three without changing what it found is
:func:`task_outbox.tenant_units.bound_organization_leg`, and it is implemented
there because ``task_outbox`` is the substrate these surfaces share: the worker
binds first, the drain binds, the DLQ reconciler binds, and every one of them
needs the same five-way decision about the connection it is holding.

This module re-exports it. The name matters: ``organization_knowledge`` imports
``bound_organization_leg`` from here, and that import is the published contract
between the knowledge surface and the platform. A second implementation here
would be two binders over one GUC -- the exact shape that produces a bind which
looks bound at one layer and reads unbound at the other.

WHAT THE LEG REFUSES, STATED HERE BECAUSE CALLERS READ THIS MODULE
------------------------------------------------------------------

An organization that is not a UUID, an empty organization, a live bind naming a
different organization, and (when a caller opts into the governed crossing) a
live bind whose identity cannot be read back. Each refusal raises
``TenantDatabaseUnitError`` and fails a read closed rather than running it under
someone else's ``app.org_id``.

There is NO tenant-database leg in this product. The source carried a second leg
that published a database-alias token so the router could follow the bind per
model; Binah has one database, so that token would be a no-op dressed as a bind.
"""

from __future__ import annotations

from task_outbox.tenant_units import (
    TenantDatabaseUnitError,
    bound_organization_leg,
    bound_organization_leg_for_read,
    organization_identity,
)

__all__ = [
    "TenantDatabaseUnitError",
    "bound_organization_leg",
    "bound_organization_leg_for_read",
    "organization_identity",
]
