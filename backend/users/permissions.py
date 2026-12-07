"""Narrow DRF permission classes for multi-tenant RBAC.

Ported from ``backend/users/permissions.py``. Three classes, each answering one
question, plus one object-level ownership rule:

``IsOrganizationMember``
    The request acts for an organization, and the actor holds a role in it. A
    ``viewer`` may read and may not write.

``IsOrganizationMemberViewerWriteExempt``
    The same, without the viewer-write refusal, for the short enumerated list of
    call sites where refusing a viewer would be wrong: a POST-shaped READ, or a
    DEFERRAL to a stricter action-aware authority downstream.

``IsOrganizationAdmin``
    The actor is an administrator OF THE REQUEST'S ORGANIZATION.

``IsSameOrganization`` / ``IsOwnProfileForWrites``
    Object-level rules: a foreign-organization object is refused, and a peer may
    not patch or delete somebody else's profile.

There is deliberately no ``IsSuperAdmin`` and no ``IsOwnerOrAdmin``. The source
deleted both (dead code whose names invited reuse), and the administrator
branch of the second is exactly the generic peer write ``IsOwnProfileForWrites``
exists to close.
"""

from rest_framework import permissions

from .access_roles import TENANT_ADMIN_ROLES, normalize_platform_role, resolve_actor_platform_role

#: The role that reads but does not write. A module constant rather than a
#: literal at each comparison, because three places below have to mean the same
#: thing by it.
VIEWER_ROLE = "viewer"


def effective_request_organization(request):
    """The ONE organization a request acts for.

    Each request acts for exactly one organization, and authority comes only
    from the ``Membership`` in that organization:

    * ``request.organization`` when it is not ``None``. The tenant middleware
      sets it from the session claim (or the actor's profile on paths with no
      session claim), so it names the organization the request connection is
      bound to.
    * else the actor's own ``UserProfile.organization`` mirror. This is what
      ``force_authenticate`` and ``APIRequestFactory`` callers receive: they
      reach the permission classes with no ``request.organization``.

    It never returns more than one organization, and it NEVER reads an
    ``organization_id`` from a payload: a payload names an operand, not an
    authority. On a request bound to organization X, a profile naming Y confers
    nothing -- ``resolve_actor_platform_role`` compares the mirror against the
    organization it is given and denies on a mismatch.
    """

    organization = getattr(request, "organization", None)
    if organization is not None:
        return organization
    profile = getattr(getattr(request, "user", None), "profile", None)
    return getattr(profile, "organization", None)


class IsOrganizationMember(permissions.BasePermission):
    """Require membership of an organization, and keep a viewer read-only.

    Membership alone used to be the whole rule, which made ``viewer`` a role
    with no meaning on any write. The refusal lives HERE rather than in a viewset
    mixin because a viewset mixin only reaches class-based views, while
    function-based views name this class directly in their own decorator -- and
    those are ordinary tenant writes too.

    The comparison folds the resolved role first: ``resolve_actor_platform_role``
    publishes a stripped but deliberately not-lowercased value, so a bare
    equality test would admit a mixed-case row silently.
    """

    message = "You must be a member of an organization to perform this action."

    #: Shown instead of ``message`` when the refusal is the viewer rule, so the
    #: two 403s are distinguishable by a caller.
    viewer_write_message = "A viewer has read-only access to this organization."

    #: Subclasses set this ``False`` to keep a viewer's write. A class attribute
    #: rather than a constructor argument because DRF instantiates permission
    #: classes from a bare class reference.
    enforce_viewer_read_only = True

    def has_permission(self, request, view):
        organization = effective_request_organization(request)
        if organization is None:
            return False
        role = resolve_actor_platform_role(actor=request.user, organization=organization)
        if role is None:
            return False
        if (
            self.enforce_viewer_read_only
            and request.method not in permissions.SAFE_METHODS
            and normalize_platform_role(role) == VIEWER_ROLE
        ):
            # DRF builds a fresh permission instance per request, so narrowing
            # the message on self does not leak into another caller's 403.
            self.message = self.viewer_write_message
            return False
        return True


class IsOrganizationMemberViewerWriteExempt(IsOrganizationMember):
    """``IsOrganizationMember`` without the viewer-write refusal.

    Declaring this is an AUDITED act: every call site is a POST-shaped read
    (nothing in the tenant changes) or a deferral to a stricter, action-aware
    authority downstream that already denies a viewer. Preempting that authority
    is not more enforcement -- it replaces an auditable denial with a generic
    one.

    NOT an exemption from membership, from ``IsOrganizationAdmin``, or from any
    object-level rule: those still run.
    """

    enforce_viewer_read_only = False


class IsOrganizationAdmin(permissions.BasePermission):
    """Only an administrator of the REQUEST's organization may act.

    The role is resolved in ``effective_request_organization(request)``, never
    in the mirror when the request is bound: an actor who is ``admin`` in their
    profile's organization and ``user`` on the bound one is not an administrator
    here.
    """

    message = "You must be an administrator to perform this action."

    def has_permission(self, request, view):
        organization = effective_request_organization(request)
        if organization is None:
            return False
        role = resolve_actor_platform_role(actor=request.user, organization=organization)
        return normalize_platform_role(role) in TENANT_ADMIN_ROLES


class IsSameOrganization(permissions.BasePermission):
    """Object-level: the object belongs to the request organization.

    Reads ``obj.organization`` when the object carries one, else
    ``obj.user.profile.organization``. It compares against the REQUEST's
    organization (falling back to the mirror exactly as the request-level rule
    does), never against whatever object the caller happened to pass.
    """

    message = "You can only access resources from your organization."

    def has_object_permission(self, request, view, obj):
        organization = effective_request_organization(request)
        if organization is None:
            return False
        if hasattr(obj, "organization"):
            return obj.organization_id == organization.id
        profile = getattr(getattr(obj, "user", None), "profile", None)
        return getattr(profile, "organization_id", None) == organization.id


class IsOwnProfileForWrites(permissions.BasePermission):
    """Object-level ownership for the generic profile detail route.

    The inherited ``IsOrganizationMember`` implements ``has_permission`` alone,
    so without this class authorization would stop at organization membership
    and never reach the object: any member could patch a peer's ``phone``,
    ``avatar_url`` or ``timezone`` and -- because a ModelViewSet exposes
    ``destroy`` -- delete a peer's profile outright. ``UserProfile.user`` is a
    OneToOne, so a deleted profile leaves the ``User`` with no profile at all and
    every later request for that person resolves no organization: a permanent
    lockout, from an unprivileged route.

    The whole rule:

    * ``SAFE_METHODS`` -> allowed. Reads stay organization-wide; ``list`` and
      ``retrieve`` are a directory and are deliberately not narrowed.
    * ``DELETE`` -> refused unconditionally, INCLUDING on one's own profile.
      Account removal goes through a deactivation path that commits the profile
      and user together under a lock.
    * anything else -> the object's user must be the requesting user.

    There is deliberately no administrator branch. Administrator authority over
    peers is preserved through the ``update_role`` / ``deactivate`` actions,
    each of which declares its own ``permission_classes`` -- which REPLACES the
    viewset list, so this class never enters their chain.

    Refusal is 403, not 404: ``list`` and ``retrieve`` already disclose that the
    profile exists, and a 404 would be indistinguishable from the genuine
    cross-organization 404 that queryset scoping produces.
    """

    message = "You can only modify your own profile."

    def has_object_permission(self, request, view, obj):
        if request.method in permissions.SAFE_METHODS:
            return True

        if request.method == "DELETE":
            self.message = (
                "Profiles cannot be deleted through this endpoint. "
                "Use the administrator deactivate action instead."
            )
            return False

        return obj.user_id == request.user.id
