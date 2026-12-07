"""The sole dedicated-versus-shared classifier for database residency.

This module is the single authority that answers "does this tenant live in the
shared database or in a dedicated one?". It classifies on the control-plane
placement **tier** and on nothing else.

WHY TIER AND NEVER THE SECRET ARN. The source's predecessor inference read
dedicated-ness out of the presence of ``database_secret_arn``. That inference is
not merely implicit, it is wrong: uniqueness on that column is dedicated-scoped
only, so a shared row may legitimately carry the SAME ARN as a dedicated row, and
presence of an ARN therefore proves nothing about residency. Classify on tier.

WHAT BINAH ACTUALLY USES. Binah runs one shared Postgres instance with
row-level security: ``TENANT_DB_ROUTING_ENABLED`` is False and there is no
control-plane roster, so no product path classifies a tenant at runtime. The
module is still landed in full because three things read it and each must get a
truthful answer rather than a constant:

* ``organization_knowledge.services`` asks :func:`tenant_db_routing_enabled` to
  decide whether a residency resolve is worth doing at all. With the flag off
  the resolve is skipped, which is what keeps a single-database read on the one
  alias without a roster round trip.
* ``tenancy.connection_manager`` types its bound token on :class:`TenantTier`, so
  the vocabulary has to exist before the token does.
* ``tenancy.management.tenant_command`` refuses an unnamed tenant only when a
  misplacement is possible, and that is exactly the flag's question.

TWO DISTINCT REFUSE CASES, NEVER A FALL-THROUGH. The control plane emits
``"tier": None`` whenever a tenant has no active placement (a create that omits
the placement block, or a tenant mid-relocation), and a future control-plane
release may add a tier string this build does not know. Both refuse, and they
refuse *differently* (:class:`MissingTenantTierError` versus
:class:`UnrecognizedTenantTierError`). Neither may fall through to shared, because
``None -> shared -> default`` silently writes a dedicated tenant's rows into the
shared database.

Refusal diagnostics carry no subdomain and no host. The control-plane resolve
read is fail-uniform by design (empty-detail errors, no existence oracle), and a
subdomain-bearing refusal message here would reinstate exactly the oracle that
design removes. Refusal messages name the tier token only.
"""

from __future__ import annotations

import enum

from typing import Any, Mapping, Optional

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, connections


class TenantTier(enum.Enum):
    """Where a tenant's rows physically live.

    Deliberately two-valued. The control plane models ``cell_of_one`` as a third
    *tier* value, but architecturally it is a cell-size dial (a degenerate cell
    dialed to N=1, same stamp) that shares the dedicated tier's connection
    coordinates -- so for database residency it is DEDICATED, not a third case.
    """

    SHARED = "shared"
    DEDICATED = "dedicated"


#: Control-plane placement tier strings. MIRRORED, never imported: the monolith
#: holds zero control-plane imports and the control-plane service holds zero
#: monolith imports, so these two trees never load in one process.
CP_TIER_SHARED = "tier1_shared"
CP_TIER_DEDICATED = "tier2_dedicated"
CP_TIER_CELL_OF_ONE = "cell_of_one"

#: The complete recognised mapping. A tier string absent from this mapping is an
#: :class:`UnrecognizedTenantTierError`, never a default.
RECOGNISED_TIERS: Mapping[str, TenantTier] = {
    CP_TIER_SHARED: TenantTier.SHARED,
    CP_TIER_DEDICATED: TenantTier.DEDICATED,
    CP_TIER_CELL_OF_ONE: TenantTier.DEDICATED,
}


class TenantTierError(RuntimeError):
    """Fail-closed refusal from the tier classifier.

    Never carries a subdomain, host or organization id: the control-plane resolve
    read is fail-uniform, and a refusal must not become an existence oracle.
    """


class MissingTenantTierError(TenantTierError):
    """No tier at all -- the routing row's ``tier`` is absent, ``None`` or blank.

    The control plane emits this for a tenant with no active placement. It is a
    DISTINCT case from an unrecognised tier: the tenant has no residency answer
    yet, so there is nothing to route to.
    """


class UnrecognizedTenantTierError(TenantTierError):
    """A tier string this build does not know.

    A control-plane release that adds a placement tier reaches this branch.
    Refusing is the point: guessing SHARED would write a dedicated tenant's rows
    into the shared database.
    """


def classify_tier(raw: Any) -> TenantTier:
    """Classify a control-plane tier string into a :class:`TenantTier`.

    Raises :class:`MissingTenantTierError` for absent/blank/``None`` and
    :class:`UnrecognizedTenantTierError` for an unknown string. Never returns a
    fallback.
    """

    if raw is None:
        raise MissingTenantTierError(
            "tenant placement carries no tier (no active placement, or a tenant "
            "mid-relocation); refusing to infer database residency (fail closed)"
        )
    token = str(raw).strip()
    if not token:
        raise MissingTenantTierError(
            "tenant placement carries a blank tier; refusing to infer DB "
            "residency (fail closed)"
        )
    tier = RECOGNISED_TIERS.get(token)
    if tier is None:
        raise UnrecognizedTenantTierError(
            f"tenant placement tier {token!r} is not recognised by this build; "
            "refusing to infer DB residency (fail closed)"
        )
    return tier


def tier_from_routing(routing: Optional[Mapping[str, Any]]) -> TenantTier:
    """Classify the tier carried on a resolver routing row.

    ``routing`` is the secret-free routing representation the control plane
    serves. A ``None`` routing row and a routing row without a ``tier`` key are
    the same MISSING case.
    """

    if not routing:
        raise MissingTenantTierError(
            "no routing row, so no tier; refusing to infer DB residency "
            "(fail closed)"
        )
    return classify_tier(routing.get("tier"))


#: Non-tenant aliases. These are read-only source connections in the source tree,
#: never a routing target and never an atomic alias.
READ_ONLY_SOURCE_ALIAS = "research_database"
READ_ONLY_ALIAS_PREFIXES = ("v2_readonly", "source_readonly_")


def is_non_tenant_alias(alias: Any) -> bool:
    """True for ``default`` and for every declared read-only source alias.

    ``allow_migrate`` ABSTAINS (returns ``None``) for every alias this answers
    true for; the partition only answers ``True``/``False`` on registered tenant
    aliases.
    """

    token = str(alias or "").strip()
    if not token:
        return True
    if token == DEFAULT_DB_ALIAS or token == READ_ONLY_SOURCE_ALIAS:
        return True
    return any(token.startswith(prefix) for prefix in READ_ONLY_ALIAS_PREFIXES)


def is_registered_tenant_alias(alias: Any) -> bool:
    """True when ``alias`` names a tenant database this process may route to.

    The public predicate the pre-migrate guard widens through -- never a raw
    ``connections.databases`` membership test, which would answer true for
    ``default`` and for every read-only source alias.

    Two recognition legs, deliberately:

    1. the connection manager's own alias registry (the seam registered it), and
    2. RUNTIME-INJECTED aliases -- a two-database test template injects a second
       alias into ``settings.DATABASES`` and ``connections.databases`` AFTER
       ``django.setup()``, so a registry-only predicate would answer false for
       exactly the alias the two-database proof routes to.

    Reading ``connections.databases`` is legitimate everywhere; only MUTATION is
    seam-owned, so this predicate needs no authority declaration of its own.
    """

    token = str(alias or "").strip()
    if not token or is_non_tenant_alias(token):
        return False
    # Deferred import: ``connection_manager`` imports this module at module scope
    # (it types its bound token on ``TenantTier``), so the reverse edge must stay
    # function-local.
    from tenancy import connection_manager

    if token in connection_manager.registered_tenant_aliases():
        return True
    return token in connections.databases


def tenant_db_routing_enabled() -> bool:
    """The ``TENANT_DB_ROUTING_ENABLED`` gate.

    Defaults False, and Binah's settings declare it False. With the flag off
    ``DATABASE_ROUTERS`` resolves to ``[]``, the middleware bind is a no-op and
    the public alias accessor returns ``DEFAULT_DB_ALIAS`` -- the three legs that
    together make flag-off byte-identical to a build with no routing concept.
    """

    return bool(getattr(settings, "TENANT_DB_ROUTING_ENABLED", False))
