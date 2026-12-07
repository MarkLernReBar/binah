"""Users-owned service boundary for Command Center organization access.

WHY THIS EXISTS RATHER THAN COMMAND CENTER IMPORTING ``users.models``. A
capability layer that reads another module's tables becomes a second authority
over the rows it is supposed to be gated by. So every organization and
membership read a capability needs crosses this boundary, and the module that
owns the tables decides what a read means.

THE ROLE ANSWER IS NOT HERE. ``users.access_roles`` is the one authority: an
active ``Membership`` row answers, and an actor with no active row resolves to no
role, which every caller must read as DENY. This module WRAPS that resolution in
the projection a capability needs -- a membership id, an organization id, a user
id and a role -- and never invents a second rule for who holds what.

TWO AUTHORITY ENTRY POINTS, AND THE DIFFERENCE IS REAL
------------------------------------------------------

:func:`resolve_active_membership_authority`
    An AUTHENTICATED request actor. Requires ``is_authenticated``, because a
    request that is not signed in has no authority to resolve.

:func:`resolve_linked_membership_authority`
    A TRUSTED PRINCIPAL resolved from a ``CallContext`` -- a worker, a
    capability invocation, a scheduled task. There is no request and no sign-in
    to check; the principal was already trusted by the caller, so the question is
    only whether an active membership exists for that pair.

Both read the SAME helper over the same rows, so they cannot drift into two
answers for the same actor. In the source tree the second additionally required
an identity-provider link (``cognito_sub``). Binah authenticates with a Django
password over a session cookie and has no identity provider to link, so the link
is not a discriminator here and neither function reads one. The stricter fact
that remains -- an ACTIVE membership row, with no profile-role fallback -- is
preserved exactly.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping
from uuid import UUID

from .access_roles import TENANT_ADMIN_ROLES, normalize_platform_role
from .command_center_read_model import (
    find_active_membership,
    find_organization_by_id,
    find_organization_by_slug,
    find_unique_active_membership,
    find_user_by_id,
    get_organization_by_id,
    get_organization_by_slug,
    list_active_memberships,
    list_active_organizations,
    list_operator_directory_organizations,
)

__all__ = [
    "ActiveMembershipSummary",
    "LinkedMembershipAuthority",
    "compact_organization",
    "find_active_membership_summary",
    "find_command_center_organization_by_id",
    "find_command_center_organization_by_slug",
    "find_command_center_user_by_id",
    "get_command_center_organization_by_id",
    "get_command_center_organization_by_slug",
    "list_active_membership_summaries",
    "list_active_organization_refs",
    "list_operator_organization_refs",
    "organization_ref_id",
    "resolve_active_membership_admin_authority",
    "resolve_active_membership_authority",
    "resolve_linked_membership_authority",
]


@dataclass(frozen=True, slots=True)
class LinkedMembershipAuthority:
    """The membership a capability acts under.

    Frozen and slot-based so a caller cannot mutate the authority it was handed
    and then authorize against the mutated copy.
    """

    membership_id: UUID
    organization_id: UUID
    user_id: str
    role: str


@dataclass(frozen=True, slots=True)
class ActiveMembershipSummary:
    """One member of a directory page, without their profile settings."""

    membership_id: UUID
    organization_id: UUID
    user_id: str
    display_name: str
    email: str | None
    role: str
    role_label: str


def _active_membership_summary(membership: Any) -> ActiveMembershipSummary:
    user = membership.user
    role = normalize_platform_role(membership.role)
    email = str(user.email or "").strip() or None
    display_name = str(user.get_full_name() or "").strip()
    if not display_name:
        display_name = email or str(user.get_username() or "").strip() or "Member"
    role_label = str(membership.get_role_display() or "").strip()
    if not role_label or role_label == role:
        role_label = role.replace("_", " ").title()
    return ActiveMembershipSummary(
        membership_id=UUID(str(membership.id)),
        organization_id=UUID(str(membership.organization_id)),
        user_id=str(membership.user_id),
        display_name=display_name,
        email=email,
        role=role,
        role_label=role_label,
    )


def _authority_from_membership(membership: Any) -> LinkedMembershipAuthority | None:
    """The one place a membership row becomes an authority projection."""

    role = normalize_platform_role(membership.role)
    if not role:
        # An off-vocabulary role is a grant nobody can match, and folding it onto
        # a live role would hand it to everyone holding that role. Deny.
        return None
    return LinkedMembershipAuthority(
        membership_id=UUID(str(membership.id)),
        organization_id=UUID(str(membership.organization_id)),
        user_id=str(membership.user_id),
        role=role,
    )


def compact_organization(organization: Any) -> dict[str, Any]:
    """The minimal organization reference a sweep or a caller needs.

    No ``lifecycle_state``: this build's ``Organization`` has none, and a
    fabricated empty string would read as a real state to the caller comparing
    it. ``is_active`` is the gate that exists.
    """

    return {
        "id": str(organization.id),
        "slug": organization.slug,
        "name": organization.name,
        "is_active": bool(organization.is_active),
    }


def get_command_center_organization_by_slug(slug: str) -> Any:
    return get_organization_by_slug(slug)


def get_command_center_organization_by_id(organization_id: object) -> Any:
    return get_organization_by_id(organization_id)


def find_command_center_organization_by_id(organization_id: object) -> Any | None:
    return find_organization_by_id(organization_id)


def find_command_center_organization_by_slug(slug: str) -> Any | None:
    return find_organization_by_slug(slug)


def find_command_center_user_by_id(user_id: object) -> Any | None:
    return find_user_by_id(user_id)


def resolve_linked_membership_authority(
    *,
    organization: Any,
    actor: Any,
) -> LinkedMembershipAuthority | None:
    """Authority for a TRUSTED PRINCIPAL that was not resolved from a request.

    No ``is_authenticated`` gate, because there is no sign-in to check: the
    caller already trusted the principal and resolved it to an ``auth.User``. What
    is NOT relaxed is the authority rule -- an ACTIVE ``Membership`` row or
    nothing, with no ``UserProfile.role`` fallback, because the mirror is not an
    authority.
    """

    if organization is None or actor is None or not getattr(actor, "is_active", False):
        return None
    membership = find_unique_active_membership(
        organization_id=getattr(organization, "id", None),
        user_id=getattr(actor, "pk", None),
    )
    if membership is None:
        return None
    return _authority_from_membership(membership)


def resolve_active_membership_authority(
    *,
    organization: Any,
    actor: Any,
) -> LinkedMembershipAuthority | None:
    """Authority for an authenticated request actor through its exact Membership."""

    if (
        organization is None
        or actor is None
        or not getattr(actor, "is_authenticated", False)
        or not getattr(actor, "is_active", False)
    ):
        return None
    membership = find_unique_active_membership(
        organization_id=getattr(organization, "id", None),
        user_id=getattr(actor, "pk", None),
    )
    if membership is None:
        return None
    return _authority_from_membership(membership)


def resolve_active_membership_admin_authority(
    *,
    organization: Any,
    actor: Any,
) -> LinkedMembershipAuthority | None:
    """Organization-admin authority from the same active Membership.

    Admin is a NARROWING of member, never a separate read: it resolves the member
    authority first and then refuses a role outside ``TENANT_ADMIN_ROLES``, so the
    two answers cannot disagree about whether the membership is active.
    """

    authority = resolve_active_membership_authority(
        organization=organization,
        actor=actor,
    )
    if authority is None or authority.role not in TENANT_ADMIN_ROLES:
        return None
    return authority


def list_active_membership_summaries(
    *,
    organization: Any,
    search: str = "",
    after_membership_id: UUID | None = None,
    limit: int = 51,
) -> list[ActiveMembershipSummary]:
    """A bounded, stable member directory without profile settings."""

    organization_id = getattr(organization, "id", None)
    if organization_id is None:
        return []
    return [
        _active_membership_summary(membership)
        for membership in list_active_memberships(
            organization_id=organization_id,
            search=search,
            after_membership_id=after_membership_id,
            limit=limit,
        )
    ]


def find_active_membership_summary(
    *,
    organization: Any,
    membership_id: object,
) -> ActiveMembershipSummary | None:
    """One minimal active member projection from the requested organization."""

    organization_id = getattr(organization, "id", None)
    if organization_id is None:
        return None
    membership = find_active_membership(
        organization_id=organization_id,
        membership_id=membership_id,
    )
    return _active_membership_summary(membership) if membership is not None else None


def list_active_organization_refs(
    *,
    slugs: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Every active organization as a reference dict, for a fleet sweep."""

    return [
        compact_organization(organization)
        for organization in list_active_organizations(slugs=slugs)
    ]


def organization_ref_id(ref: Mapping[str, Any]) -> str:
    return str(ref.get("id") or "").strip()


def list_operator_organization_refs() -> list[dict[str, Any]]:
    """Every organization, active or not, for an operator-facing scan."""

    return [
        compact_organization(organization)
        for organization in list_operator_directory_organizations()
    ]
