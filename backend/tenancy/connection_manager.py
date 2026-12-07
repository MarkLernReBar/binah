"""The single sanctioned source of a database alias for a tenant statement.

The source tree routes tenant rows onto per-tenant databases and this module is
where that routing lives. Binah runs on ONE shared Postgres instance with
row-level security, so there is nothing to route: every caller gets the same
alias. The module and the accessor are kept anyway, because every call site
that will need routing later already asks here, and because ``using=`` must
never be a literal sprinkled through tenant code -- a literal is what makes a
future cutover a search-and-replace with no compiler help.

Deliberately NOT here: mutating ``connections.databases``, templated DSNs,
secret fetches. If this build ever grows per-tenant databases, those arrive as
a new function in this module and no call site changes.

WHAT THE RESIDENCY API MEANS IN A ONE-DATABASE BUILD
----------------------------------------------------

The source carries a full alias registry, a control-plane roster client and
secret resolution because it runs a shared database plus N dedicated ones. Binah
runs exactly one, so the same API is implemented as its own degenerate but
TRUTHFUL case rather than omitted:

``BoundTenantDatabase``
    The residency token. ``tier`` is always present once anything is bound;
    ``alias`` is ``None`` for the shared database (which is the only database
    here, so it is always ``None`` in practice); ``organization_id`` records
    which organization the bind was made for.

``bind_tenant_database``
    Publishes the token for the block and yields the effective alias. It issues
    no ``set_config`` and opens no transaction -- the ``app.org_id`` GUC has
    exactly one writer (``tenancy.rls``) and adding a second here is how the
    source once lost its bind.

``resolve_tenant_db_binding``
    Answers "which database holds this organization's rows". In this build that
    is a real question with a real answer: the one this process serves, provided
    the organization row exists in it. An unknown organization answers ``None``
    -- the callers' own "not a tenant of this cell, refuse" leg -- rather than
    defaulting to shared.

``registered_tenant_aliases``
    The set of aliases this process has registered as tenant databases. Empty,
    because registering one is the routing feature this build does not have.

``alias_connection_fingerprint``
    A digest of the connection config registered for an alias. Not a DSN, and
    its only job is to tell "the same alias, repointed" apart from "the same
    alias".

``TenantConnectionError``
    The fail-closed refusal. Raised for an alias this process does not have
    configured, so a caller that asked for a database that is not there fails
    loudly instead of quietly reading the shared one.
"""

from __future__ import annotations

import hashlib
import json

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional
from uuid import UUID

from django.db import DEFAULT_DB_ALIAS, connections

from tenancy.tiers import TenantTier


class TenantConnectionError(RuntimeError):
    """Fail-closed refusal from the connection manager.

    Raised for every non-openable outcome -- a requested alias this process has
    no configured connection for, or a bind whose alias is blank -- so a caller
    never proceeds on an unbound or foreign connection.
    """


@dataclass(frozen=True)
class BoundTenantDatabase:
    """The bound-database token.

    ``tier`` is always present once anything is bound. ``alias`` is ``None`` for
    a tenant whose rows live in the default database, which in this build is
    every tenant.

    ``organization_id`` RECORDS the organization the bind was made for, as a
    normalized UUID string, or ``None`` when the binder supplied no usable one.
    It is a COMPARISON RECORD, not an authority: :mod:`tenancy.context` stays the
    one organization authority.

    ``compare=False`` on ``organization_id`` IS LOAD-BEARING. Token equality and
    hashing stay ``(tier, alias)``, so an assertion that compares a token with
    ``BoundTenantDatabase(tier=..., alias=...)`` keeps its meaning, and two
    tokens for the same database compare equal whatever organization they record.
    """

    tier: TenantTier
    alias: Optional[str] = None
    organization_id: Optional[str] = field(default=None, compare=False)


def _recorded_organization(value: Any) -> Optional[str]:
    """``str(UUID(value))``, or ``None`` for a blank or non-UUID value.

    The token's organization is an observation record, so an unusable value
    records nothing rather than raising inside a bind that would otherwise
    succeed.
    """

    if value is None:
        return None
    try:
        return str(UUID(str(value).strip()))
    except (TypeError, ValueError, AttributeError):
        return None


#: The SINGLE bound-database ContextVar. Its name carries no "org": ``tenancy
#: .context`` is the sole organization-context authority, and a parallel
#: org-holding ContextVar would be a second one. Written only by
#: :func:`bind_tenant_database`; read only through the accessors below.
_TENANT_DB_BINDING: ContextVar[Optional[BoundTenantDatabase]] = ContextVar(
    "tenant_db_binding", default=None
)


def _configured_alias(alias: Any) -> Optional[str]:
    """``alias`` when this process has a configured connection for it, else ``None``."""

    token = str(alias or "").strip()
    if not token:
        return None
    return token if token in connections.databases else None


def current_tenant_db_binding() -> Optional[BoundTenantDatabase]:
    """The residency token bound for this block, or ``None``.

    ``None`` means no ``bind_tenant_database`` scope is open here. It is NOT a
    claim that the organization has no database: every caller that needs the
    alias asks :func:`current_tenant_db_alias`, which answers for the unbound
    case too.
    """

    return _TENANT_DB_BINDING.get()


def current_tenant_db_alias() -> str:
    """The alias every tenant-scoped ORM statement must use.

    The bound token's alias when a bind named one AND this process has that
    connection configured; otherwise ``DEFAULT_DB_ALIAS``. In this one-database
    build no product path binds a second alias, so this answers ``default``
    everywhere -- but the accessor reads the token rather than ignoring it, so a
    bind that names a configured alias is honoured instead of silently discarded.
    """

    binding = _TENANT_DB_BINDING.get()
    if binding is None:
        return DEFAULT_DB_ALIAS
    return _configured_alias(binding.alias) or DEFAULT_DB_ALIAS


def registered_tenant_aliases() -> frozenset[str]:
    """The aliases this process has registered as TENANT databases.

    Empty by construction: registering a tenant alias is the per-tenant routing
    feature this build does not have. The function exists because the licensing
    sweep and the tier predicate both ask, and both must get a truthful "none"
    rather than infer residency from an alias name.
    """

    return frozenset()


def alias_connection_fingerprint(alias: Any) -> Optional[str]:
    """Fingerprint of the connection config registered for ``alias``.

    A digest of the registered config, never a DSN. Its only job is to tell "the
    same alias, repointed" apart from "the same alias", so it covers the fields a
    repoint changes. ``None`` for a blank or unconfigured alias.
    """

    token = str(alias or "").strip()
    if not token:
        return None
    config = connections.databases.get(token)
    if not config:
        return None
    material = json.dumps(
        {
            "ENGINE": config.get("ENGINE"),
            "HOST": config.get("HOST"),
            "PORT": config.get("PORT"),
            "USER": config.get("USER"),
            "NAME": config.get("NAME"),
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def resolve_tenant_db_binding(organization_id: Any) -> Optional[BoundTenantDatabase]:
    """The database holding ``organization_id``'s rows, or ``None``.

    In this build every organization's rows are in the one database this process
    serves, so the answer is that database at tier ``SHARED`` -- but only for an
    organization that actually exists here. An unknown id answers ``None``,
    which every caller reads as "this organization is not a tenant of this
    cell": refuse rather than default to shared. That distinction is the whole
    value of the function, and returning a shared token unconditionally would
    delete it.

    The read is unqualified and unbound on purpose. ``users_organization`` is
    not under a tenant row policy in this build (the policy covers the profile
    and membership tables), so there is no GUC to bind for it, and binding one
    would make this function unusable from the very paths that run before a
    tenant is known.
    """

    identity = str(organization_id or "").strip()
    if not identity:
        return None
    from users.models import Organization

    if not Organization.objects.filter(id=identity).exists():
        return None
    return BoundTenantDatabase(
        tier=TenantTier.SHARED,
        alias=None,
        organization_id=_recorded_organization(identity),
    )


@contextmanager
def bind_tenant_database(
    *,
    tier: TenantTier,
    alias: Optional[str] = None,
    organization_id: Any = None,
) -> Iterator[str]:
    """Publish the residency token for the block and yield the effective alias.

    Transaction-free and GUC-free by design: ``tenancy.rls`` owns the one
    ``app.org_id`` writer, and a binder that opened its own transaction would
    change the transaction shape of every caller that already holds one.

    A named ``alias`` must be a connection this process actually has configured.
    An unconfigured one raises :class:`TenantConnectionError` instead of falling
    back to the shared database, because a caller that asked for another database
    and silently received this one is reading the wrong tenant's rows and will
    not be told.

    The token is published even when the effective alias is the default one. That
    is not decoration: it is what lets a caller inside the block tell "residency
    was decided for this work" apart from "nobody decided", which is the
    difference between running and refusing on a path that must not guess.
    """

    if not isinstance(tier, TenantTier):
        raise TenantConnectionError(
            f"bind_tenant_database needs a TenantTier, got {type(tier).__name__}; "
            "refusing to infer database residency (fail closed)"
        )
    requested = str(alias or "").strip()
    if requested and _configured_alias(requested) is None:
        raise TenantConnectionError(
            f"no database connection is configured for alias {requested!r}; "
            "refusing to fall back to the shared database"
        )
    token = _TENANT_DB_BINDING.set(
        BoundTenantDatabase(
            tier=tier,
            alias=requested or None,
            organization_id=_recorded_organization(organization_id),
        )
    )
    try:
        yield current_tenant_db_alias()
    finally:
        _TENANT_DB_BINDING.reset(token)
