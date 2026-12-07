"""Reads of the identity rows a capability invocation must resolve to.

A capability request arrives with a PRINCIPAL -- an organization id and a subject
-- and the door must turn those into the model rows the rest of the gate reads:
the organization whose entitlements and enablement decide the action, and the
actor whose membership decides the role.

TWO RULES, BOTH LEARNED FROM THE SOURCE'S FAILURES.

The ORGANIZATION read is BOUND. It runs under the tenant's ``app.org_id`` leg, so
it answers for the organization it was asked about on a connection that may
already carry a bind, and it refuses a conflicting one. An unbound read would
return no row under a fail-closed policy, and the caller would report "unknown
organization" for a row that exists -- the wrong refusal, at the point where the
operator can do least about it.

The USER read is NOT bound: ``auth.User`` is not an organization-scoped table,
so there is nothing for the policy to scope, and binding would only widen the
transaction a caller holds. An absent or malformed subject answers ``None``
rather than raising, because the gate treats "no actor" as a denial and a
malformed identifier must not become an exception at the door.

A ROLE IS NEVER READ HERE. ``users.access_roles.resolve_actor_platform_role`` is
the one authority for that, and it reads ``Membership``. This module deliberately
does not grow a second one.
"""

from __future__ import annotations

from typing import Any

from django.contrib.auth import get_user_model

from task_outbox.organization_read import find_organization, get_organization
from tenancy.context import organization_scope
from users.access_roles import resolve_actor_platform_role

__all__ = [
    "find_command_center_organization_by_id",
    "find_command_center_user_by_id",
    "get_command_center_organization_by_id",
    "resolve_platform_role",
]


def get_command_center_organization_by_id(organization_id: object) -> Any:
    """The organization, or ``Organization.DoesNotExist``."""

    return get_organization(organization_id)


def find_command_center_organization_by_id(organization_id: object) -> Any | None:
    """The organization, or ``None`` when the id is blank or unknown."""

    return find_organization(organization_id)


def find_command_center_user_by_id(user_id: object) -> Any | None:
    """The auth user with this primary key, or ``None``.

    A blank, malformed or non-existent subject is ``None``: the capability gate
    reads that as DENY, which is the correct answer for a subject that names
    nobody. Raising here would turn a bad token into a 500.
    """

    normalized_id = str(user_id or "").strip()
    if not normalized_id:
        return None
    try:
        return get_user_model().objects.filter(pk=normalized_id).first()
    except (TypeError, ValueError, ArithmeticError):
        return None


def resolve_platform_role(*, actor: Any, organization: Any) -> str | None:
    """The actor's platform role in ``organization``, or ``None`` for DENY.

    THE AMBIENT ORGANIZATION IS SET FOR THE READ, AND THAT IS THE WHOLE REASON
    THIS WRAPPER EXISTS. ``users.access_roles.resolve_actor_platform_role`` is the
    one role authority and it is correct on its own: it binds ``app.org_id`` on
    the connection before touching ``actor.profile``. But this product also
    enables the organization-scoped managers, and THOSE read the ambient
    organization contextvar, not the GUC. With no ambient organization in place
    the reverse descriptor ``actor.profile`` resolves through a manager that
    returns ``.none()``, so the authority sees no profile and answers DENY -- a
    correct-looking denial for an actor who genuinely holds the role, which is
    indistinguishable from a real one at the call site.

    So the door publishes the ambient organization for the duration of the read
    and restores what it found. No second authority is introduced: the role still
    comes from ``Membership`` through that one function.
    """

    organization_id = getattr(organization, "id", None)
    if actor is None or not organization_id:
        return None
    with organization_scope(organization_id=organization_id):
        return resolve_actor_platform_role(actor=actor, organization=organization)
