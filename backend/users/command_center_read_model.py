"""Organization and membership read models consumed by Command Center.

THE BOUNDARY THIS MODULE IS. ``command_center`` may not import ``users.models``:
a control-plane surface reading another module's tables directly is how a
capability layer becomes a second authority over the rows it is supposed to be
gated by. So the reads live here, in the module that owns the tables, and
``users.command_center_service`` is the only thing that calls them.

EVERY MEMBERSHIP READ BINDS ITS OWN ORGANIZATION. ``tenancy.scoping`` replaces
``objects`` with a manager that resolves to ``.none()`` when no organization is
bound, and the RLS policy scopes rows to ``app.org_id``. An authorization read
that runs unbound therefore returns zero rows, and a caller reads that as "this
actor has no membership" -- a DENY with the wrong cause. ``unscoped`` bypasses
the MANAGER but never the POLICY, so each read here names the organization as an
explicit predicate AND binds it. A failed bind denies; it never runs the read
unbound and reports an empty result as though the organization were empty.

WHY THE PREDICATE IS EXPLICIT WHEN THE BIND ALREADY SCOPES. The ambient scope can
only SUBTRACT rows the caller asked for. Subtracting rows from an authorization
read is not a degraded read, it is an inverted one: a revoked membership that
cannot be seen is indistinguishable from one never granted, and the weaker
fallback wins. So an authorization read either pins its organization and binds,
or treats empty as deny.

WHAT IS ABSENT AND WHY. ``Organization`` in this build has no
``lifecycle_state`` column: a tenant is active or it is not, and ``is_active`` is
the gate the middleware and the permission classes read. The reference payload
therefore carries ``is_active`` and no lifecycle string, rather than a
fabricated empty one that a caller could mistake for a real state.
"""

from __future__ import annotations

from typing import Any, Iterable
from uuid import UUID

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db.models import Q

from users.access_roles import OrganizationBindError, organization_bound, unscoped
from users.models import Membership, Organization

__all__ = [
    "find_active_membership",
    "find_organization_by_id",
    "find_organization_by_slug",
    "find_unique_active_membership",
    "find_user_by_id",
    "get_organization_by_id",
    "get_organization_by_slug",
    "list_active_memberships",
    "list_active_organizations",
    "list_operator_directory_organizations",
]


def get_organization_by_slug(slug: str) -> Organization:
    """The organization with this slug, or ``Organization.DoesNotExist``."""

    return Organization.objects.get(slug=str(slug or "").strip())


def get_organization_by_id(organization_id: object) -> Organization:
    """The organization with this id, or ``Organization.DoesNotExist``."""

    return Organization.objects.get(id=organization_id)


def find_organization_by_id(organization_id: object) -> Organization | None:
    """The organization, or ``None`` when the id is blank or unknown.

    A malformed id answers ``None`` rather than raising: the capability gate reads
    ``None`` as "unknown organization", which is the right refusal for a token
    naming nobody, and an exception there would become a 500.
    """

    normalized_id = str(organization_id or "").strip()
    if not normalized_id:
        return None
    try:
        return Organization.objects.filter(id=normalized_id).first()
    except (TypeError, ValueError, ArithmeticError, ValidationError):
        # ``id`` is a UUID column, so a non-UUID string is a Django
        # ``ValidationError`` from the field's own to-python conversion, not a
        # ``ValueError``. Both mean "this id names nobody".
        return None


def find_organization_by_slug(slug: str) -> Organization | None:
    normalized_slug = str(slug or "").strip()
    if not normalized_slug:
        return None
    return Organization.objects.filter(slug=normalized_slug).first()


def find_user_by_id(user_id: object) -> Any | None:
    """Resolve an identity through the auth-owned read boundary.

    ``auth.User`` is not an organization-scoped table, so there is nothing for
    the policy to scope and no bind to take. A blank or malformed id answers
    ``None``.
    """

    normalized_id = str(user_id or "").strip()
    if not normalized_id:
        return None
    try:
        return get_user_model().objects.filter(pk=normalized_id).first()
    except (TypeError, ValueError, ArithmeticError, ValidationError):
        return None


def find_unique_active_membership(
    *,
    organization_id: object,
    user_id: object,
) -> Membership | None:
    """Exactly one active membership for an active local user, or ``None``.

    UNIQUENESS IS CHECKED, NOT ASSUMED. A partial unique constraint enforces one
    row per ``(organization, user)`` today, so two matches mean the constraint is
    gone or the read is not scoped the way this function believes. Answering
    ``None`` in that case denies, which is the only safe reading of "this actor's
    authority is ambiguous".
    """

    normalized_organization_id = str(organization_id or "").strip()
    normalized_user_id = str(user_id or "").strip()
    if not normalized_organization_id or not normalized_user_id:
        # Refuse BEFORE any bind: there is no organization to bind, and an empty
        # GUC is not a bind.
        return None
    try:
        with organization_bound(normalized_organization_id):
            matches = list(
                unscoped(Membership)
                .select_related("user")
                .filter(
                    organization_id=normalized_organization_id,
                    user_id=normalized_user_id,
                    user__is_active=True,
                    is_active=True,
                )
                .order_by("id")[:2]
            )
    except (TypeError, ValueError, OrganizationBindError):
        # A failed bind denies: the read must not run unbound and report no
        # membership for a member it cannot see.
        return None
    return matches[0] if len(matches) == 1 else None


def list_active_memberships(
    *,
    organization_id: object,
    search: str = "",
    after_membership_id: UUID | None = None,
    limit: int = 51,
) -> list[Membership]:
    """A bounded, stably-ordered page of active, user-backed memberships.

    Ordered by ``id`` and paged by ``id > cursor`` so a page boundary is a total
    order rather than an offset that drifts when a row is added. The cursor is
    parsed BEFORE the bind, so a malformed one refuses without opening a
    transaction.
    """

    normalized_organization_id = str(organization_id or "").strip()
    if not normalized_organization_id:
        return []
    try:
        bounded_limit = max(1, min(51, int(limit)))
    except (TypeError, ValueError):
        bounded_limit = 51
    after_id: UUID | None = None
    if after_membership_id is not None:
        try:
            after_id = UUID(str(after_membership_id))
        except (TypeError, ValueError):
            return []
    memberships = (
        unscoped(Membership)
        .select_related("user")
        .filter(
            organization_id=normalized_organization_id,
            user__isnull=False,
            user__is_active=True,
            is_active=True,
        )
        .order_by("id")
    )
    # Bounded term count: a caller cannot turn a directory page into an
    # unbounded OR-of-LIKE scan.
    normalized_search = str(search or "").strip()[:255]
    for search_term in normalized_search.split()[:8]:
        memberships = memberships.filter(
            Q(user__first_name__icontains=search_term)
            | Q(user__last_name__icontains=search_term)
            | Q(user__email__icontains=search_term)
            | Q(user__username__icontains=search_term)
        )
    if after_id is not None:
        memberships = memberships.filter(id__gt=after_id)
    try:
        # Materialized INSIDE the bind: callers read ``membership.user`` after the
        # block closes, and a lazy queryset would issue that read unbound.
        with organization_bound(normalized_organization_id):
            return list(memberships[:bounded_limit])
    except OrganizationBindError:
        return []


def find_active_membership(
    *,
    organization_id: object,
    membership_id: object,
) -> Membership | None:
    """One active, user-backed membership inside the requested organization."""

    normalized_organization_id = str(organization_id or "").strip()
    if not normalized_organization_id:
        return None
    try:
        normalized_membership_id = UUID(str(membership_id))
    except (TypeError, ValueError):
        return None
    try:
        with organization_bound(normalized_organization_id):
            return (
                unscoped(Membership)
                .select_related("user")
                .filter(
                    organization_id=normalized_organization_id,
                    id=normalized_membership_id,
                    user__isnull=False,
                    user__is_active=True,
                    is_active=True,
                )
                .first()
            )
    except OrganizationBindError:
        return None


def list_active_organizations(
    *,
    slugs: Iterable[str] | None = None,
) -> list[Organization]:
    """Every active organization, optionally narrowed to some slugs.

    Ordered by ``id``: it is a UUID, so the order is stable and total but carries
    no insertion meaning. That is all a caller needs for a resumable sweep, and a
    create-if-absent writer is re-runnable by construction anyway.
    """

    organizations = Organization.objects.filter(is_active=True).order_by("id")
    if slugs:
        organizations = organizations.filter(slug__in=[str(slug) for slug in slugs])
    return list(organizations)


def list_operator_directory_organizations() -> list[Organization]:
    """Every organization, active or not, for an operator-facing sweep.

    Deliberately NOT filtered: an operator scanning for a misplacement needs the
    suspended tenants too, and naming one explicitly is an operator decision
    rather than a fleet-wide default.
    """

    return list(Organization.objects.order_by("slug"))
