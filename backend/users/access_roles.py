"""Authoritative platform-role resolution for request and capability policies.

Ported from ``backend/users/access_roles.py``. This module is the ONE place a
platform role is decided, and the decision is narrow on purpose:

    ``Membership.role`` is the ONLY authority. An active membership row answers
    -- and an actor with no active row resolves to ``None``, which every caller
    must read as DENY. ``UserProfile.role`` is a mirror written alongside the
    authority and never read as one, and a Django ``is_superuser`` flag confers
    no platform role at all: it is a shell capability, not an entitlement.

Both entry points route through one private implementation (``_role_for``) so
the single and bulk resolvers cannot drift into two authorities for the value
this module exists to unify.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

from django.db import connections, transaction

from .models import Membership


class OrganizationBindError(RuntimeError):
    """The organization GUC could not be bound for an organization-scoped read.

    Raised rather than logged-and-continued. ``bind_organization_session``
    returns a boolean precisely so a caller can refuse to run a read while
    believing RLS is bound; continuing would run the read unbound and, once the
    policy is fail-closed, silently return zero rows -- and an authorization
    read that returns nothing must become DENY, not a weaker fallback.
    """


@contextmanager
def organization_bound(organization_id: Any) -> Iterator[None]:
    """Bind ``app.org_id`` to one organization for an authorization read.

    THE SHARED BINDER, so the GUC write, the owned transaction and the restore
    are written once.

    A ``None`` or blank organization is refused BEFORE any bind call: the
    resulting empty GUC is indistinguishable from an unbind, so the read would
    silently deny and the caller would report "no role" for a reason that has
    nothing to do with the actor. Callers that legitimately have no organization
    take their not-found branch before reaching here.

    RESTORE, NOT CLEAR. ``set_config(..., true)`` is transaction-local, so a
    bind that is not undone leaves EVERY later statement in the enclosing
    transaction scoped to the organization bound here -- a cross-tenant read,
    not merely a lost bind. The previous organization is therefore re-bound on
    exit, and its value is captured from the CONNECTION's live bind before this
    binder's own atomic opens, falling back to the request contextvar only when
    no live bind exists.

    THE CONTEXTVAR ALONE WAS A MEASURED DEFECT in the source. On non-request
    paths -- workers, management commands -- the contextvar is ``None``, so a
    contextvar-only exit wrote an EMPTY ``app.org_id`` and destroyed any
    enclosing caller's bind for the rest of its transaction. Capturing the live
    bind first fixes that; a NESTED binder restores the enclosing binder's
    organization rather than the request's, which is the GUC-faithful order.
    """

    if not organization_id:
        raise OrganizationBindError(
            "refusing to bind an organization-scoped read with no organization"
        )

    # Deferred imports keep the module import graph acyclic: ``tenancy`` reaches
    # back into ``users`` for model labels, so a module-level edge here would
    # import tenancy before the app registry is ready.
    from tenancy.connection_manager import current_tenant_db_alias
    from tenancy.context import get_current_organization_id
    from tenancy.rls import bind_organization_session, organization_bind_value

    using = current_tenant_db_alias()
    live_bound_organization_id = organization_bind_value(connections[using])
    previous_organization_id = (
        live_bound_organization_id
        if live_bound_organization_id is not None
        else get_current_organization_id()
    )
    with transaction.atomic(using=using):
        if not bind_organization_session(str(organization_id), using=using):
            raise OrganizationBindError(
                "refusing to run an organization-scoped read with the RLS bind "
                "unset: under a fail-closed policy the read would return zero "
                "rows silently"
            )
        try:
            yield
        finally:
            # The boolean is swallowed DELIBERATELY, and it is not this
            # binder's entry refusal inverted: the common cause of a False
            # restore ``set_config`` is a transaction an earlier error already
            # broke, and raising from this ``finally`` would replace the
            # caller's own exception with the binder's. The entry-side refusal
            # above is the one that stops the read.
            bind_organization_session(previous_organization_id, using=using)


# ---------------------------------------------------------------------------
# Role vocabulary and the two admin sets.
#
# TWO SETS, DELIBERATELY NOT ONE. ``TENANT_ADMIN_ROLES`` is administrative
# authority WITHIN one organization. ``PLATFORM_ADMIN_ROLES`` is the
# entitlements-layer set, which additionally admits two roles the model layer
# does not declare. Collapsing them would grant lane-operator authority to
# roles that never held it, in a change that reads as deduplication. The rule
# for a new call site is: adopt the set that matches the breadth the site
# already has, and never widen one to avoid an import.
#
# MEMBERS ARE LOWERCASE AND THAT IS LOAD-BEARING: ``resolve_actor_platform_role``
# strips but does NOT lowercase, so a comparison against these sets is only
# correct once the caller normalizes.
# ---------------------------------------------------------------------------

TENANT_ADMIN_ROLES = frozenset({"admin", "superadmin"})
PLATFORM_ADMIN_ROLES = frozenset({"admin", "superadmin", "platform_admin", "owner"})

#: A BARE STRING, DELIBERATELY NOT A ONE-MEMBER FROZENSET. A one-member set is
#: the shape that quietly acquires a second member. A string forces whoever
#: wants a second role to write a membership test at the gate itself, where the
#: review sees it.
SUPERADMIN_ROLE = "superadmin"


def normalize_platform_role(value: Any) -> str:
    """Fold a role value for comparison against the sets above.

    Strip-and-lower, and deliberately nothing else. This function must never
    reference the declared role vocabulary: it returns a value instead of
    rejecting one, so a role-writer coverage check would count it as a writer
    that does not reject, and the check would fail. Folding a value ONTO the
    vocabulary is the migration data step's job, not this function's.
    """

    return str(value or "").strip().lower()


def unscoped(model):
    """The manager that is NOT filtered by the tenant contextvar.

    ``tenancy.scoping.register_organization_scoped_managers`` replaces
    ``objects`` with a context-scoped manager on every model carrying an
    ``organization`` FK, and that manager resolves to ``.none()`` when no
    organization is bound. Falls back to ``objects`` when the scoped managers
    are not registered, so behaviour is identical with the flag off.

    WHY THE UNSCOPED MANAGER IS CORRECT FOR AN AUTHORIZATION READ: every caller
    here pins ``organization`` and often the actor as an explicit predicate, so
    the ambient scope adds no isolation -- it can only subtract rows the caller
    asked for. Subtracting rows from an authorization read is not a degraded
    read, it is an INVERTED one: the layer's ``none()`` default flips
    fail-closed to fail-open the moment a caller reads an empty result as "no
    constraint found" rather than DENY. A revoked membership that cannot be seen
    is indistinguishable from one never granted, and the weaker fallback wins.
    So: an authorization read either uses the unscoped manager with an explicit
    organization predicate, or treats empty as deny -- never as a fallback.
    """

    return getattr(model, "all_objects", model.objects)


def _role_for(*, actor: Any, profile: Any, membership: Any) -> str | None:
    """THE ONLY IMPLEMENTATION OF THE DENY RULES. Both entry points route here.

    Kept private and parameterised over an already-fetched membership so the
    single and bulk resolvers cannot drift. The caller owns the organization
    check: the single resolver compares the profile against an organization the
    CALLER supplied and denies a mismatch, while the bulk resolver takes each
    profile's own organization as given.
    """

    if actor is None or not getattr(actor, "is_active", False):
        return None
    if profile is None or not getattr(profile, "is_active", False):
        return None

    # An actor with NO active Membership row resolves to NO role. There is no
    # fallback tail: not ``UserProfile.role`` (a mirror), not ``is_superuser``
    # (a shell capability). Every deny below is therefore a deny.
    if membership is None:
        return None
    if not membership.is_active:
        return None
    role = str(membership.role or "").strip()
    return role or None


def resolve_actor_platform_roles(*, profiles: Any) -> dict[Any, str | None]:
    """Resolve many profiles in ONE ``Membership`` query. Keys are profile pks.

    ``resolve_actor_platform_role`` builds its own queryset, so it cannot consume
    a ``Prefetch`` cache on the actor; the only way to serialize N profiles in a
    constant number of queries is a bulk entry point, and the only way to keep
    one meaning of "deny" is for both entry points to share ``_role_for``.

    EVERY profile passed in appears in the result. A missing key is never
    ambiguous with a deny -- deny is an explicit ``None`` value.

    CALLERS MUST HAVE ``user`` LOADED (``select_related("user")``): the active
    rules read the actor, so without it this issues a user query per instance
    and the constant-in-N property is lost somewhere the caller cannot see.

    THE ONE MEMBERSHIP QUERY IS BOUND, AND ONLY A SINGLE-ORGANIZATION CALL MAY
    BIND IT. ``unscoped`` bypasses the MANAGER but not the RLS POLICY, so an
    unbound read returns zero rows once the policy is fail-closed and every
    profile is silently denied. A bind is taken ONLY when the profiles name
    exactly ONE organization: binding one organization while the predicate spans
    several would let RLS hide every organization but that one, silently denying
    the rest. So a MULTI-organization call must never reach here -- the caller
    partitions by DISTINCT organization first and calls this once per group. A
    call that still names several organizations, or only a null one, runs
    unbound: that is a caller-contract violation, and the null-organization leg
    is exactly the case a bind is forbidden for.
    """

    profiles = list(profiles)
    if not profiles:
        return {}

    wanted = {(profile.organization_id, profile.user_id) for profile in profiles}
    organization_ids = {organization_id for organization_id, _ in wanted}

    def _newest_membership_by_pair() -> dict[tuple[Any, Any], Any]:
        newest_by_pair: dict[tuple[Any, Any], Any] = {}
        rows = (
            unscoped(Membership)
            .filter(
                organization_id__in=organization_ids,
                user_id__in={user_id for _, user_id in wanted},
            )
            .order_by("-updated_at")
        )
        # The pair filter is a cross product, so rows for (org A, user B) that
        # are not a wanted pair come back too and are discarded here. Ordering
        # is newest-first and the first hit for a pair wins, which is the same
        # row ``.order_by("-updated_at").first()`` selects in the single
        # resolver.
        for row in rows:
            pair = (row.organization_id, row.user_id)
            if pair in wanted and pair not in newest_by_pair:
                newest_by_pair[pair] = row
        return newest_by_pair

    only_organization_id = (
        next(iter(organization_ids)) if len(organization_ids) == 1 else None
    )
    if only_organization_id is None:
        newest_by_pair = _newest_membership_by_pair()
    else:
        with organization_bound(only_organization_id):
            newest_by_pair = _newest_membership_by_pair()

    return {
        profile.pk: _role_for(
            actor=getattr(profile, "user", None),
            profile=profile,
            membership=newest_by_pair.get((profile.organization_id, profile.user_id)),
        )
        for profile in profiles
    }


def resolve_actor_platform_role(*, actor: Any, organization: Any) -> str | None:
    """Return the actor's current platform role, or ``None`` when access must deny.

    Any ACTIVE ``Membership`` row for the pair is authoritative, including a
    revocation. An actor with NO active row resolves to NO role: the profile
    mirror and the Django ``is_superuser`` flag confer nothing.

    THE BIND PRECEDES THE DESCRIPTOR READ, AND IT MUST. ``actor.profile`` is a
    reverse OneToOne descriptor: the FIRST toucher issues the
    ``users_userprofile`` SELECT and every later reader consumes the cache. This
    function may be that first toucher, so without the bind a freshly loaded
    user (a management command, a worker) would issue an unbound read, and under
    a fail-closed policy that read returns nothing and every such caller denies
    silently. The organization is an ARGUMENT here, so it is known before the
    read.

    ``organization_bound`` is kept rather than a helper that refuses a
    conflicting scope: this call site must answer for the organization it was
    GIVEN, so a pre-existing scope for ANOTHER organization must be compared
    against, not turned into a raise.
    """

    if actor is None or organization is None:
        return None
    organization_id = getattr(organization, "id", None)
    if not organization_id:
        # A bind is refused for a missing organization, and an unsaved
        # organization denies exactly as the mismatch comparison below does.
        return None
    with organization_bound(organization_id):
        profile = getattr(actor, "profile", None)
        if profile is None:
            return None
        if str(getattr(profile, "organization_id", "")) != str(organization_id):
            return None
        return resolve_actor_platform_roles(profiles=[profile]).get(profile.pk)


def active_membership(*, organization: Any, user: Any) -> Membership | None:
    """The newest ACTIVE membership for ``(organization, user)``, else ``None``.

    A READ used by the middleware to attach ``request.membership`` and by the
    login view to refuse a revoked account. It is an authorization read, so it
    uses the unscoped manager with an explicit predicate (see ``unscoped``) and
    binds the organization it asks for.
    """

    if organization is None or user is None:
        return None
    organization_id = getattr(organization, "id", None)
    user_id = getattr(user, "pk", None)
    if not organization_id or not user_id:
        return None
    with organization_bound(organization_id):
        return (
            unscoped(Membership)
            .filter(
                organization_id=organization_id,
                user_id=user_id,
                is_active=True,
            )
            .order_by("-updated_at")
            .first()
        )
