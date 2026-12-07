"""Test factories for the identity surface.

Writes go through ``all_objects`` (the unscoped manager) on purpose: a factory
must be able to create a row for an organization that is not the ambient one,
and the scoped manager's whole job is to refuse exactly that. Production code
uses the same escape only for authorization reads, where the organization is an
explicit predicate.
"""

from __future__ import annotations

import itertools
import uuid

from django.contrib.auth.models import User

from users.access_roles import organization_bound
from users.models import Membership, Organization, UserProfile

_counter = itertools.count(1)


def make_organization(*, name: str | None = None, slug: str | None = None, **kwargs) -> Organization:
    n = next(_counter)
    return Organization.objects.create(
        name=name or f"Org {n}",
        slug=slug or f"org-{n}-{uuid.uuid4().hex[:6]}",
        **kwargs,
    )


def make_user(
    *,
    email: str | None = None,
    username: str | None = None,
    password: str = "correct-horse-battery",
    **kwargs,
) -> User:
    """An ``auth.User``.

    ``username`` is a separate argument because Django enforces unique usernames
    and does NOT enforce unique emails. Two accounts on the same address (one per
    organization, which the login view explicitly supports) must therefore carry
    different usernames.
    """

    n = next(_counter)
    email = email or f"user-{n}-{uuid.uuid4().hex[:6]}@example.test"
    return User.objects.create_user(
        username=username or email,
        email=email,
        password=password,
        **kwargs,
    )


def make_membership(*, organization: Organization, user: User, role: str = "user", **kwargs) -> Membership:
    with organization_bound(organization.id):
        return Membership.all_objects.create(
            organization=organization,
            user=user,
            role=role,
            **kwargs,
        )


def make_profile(*, organization: Organization, user: User, role: str = "user", **kwargs) -> UserProfile:
    with organization_bound(organization.id):
        return UserProfile.all_objects.create(
            organization=organization,
            user=user,
            role=role,
            **kwargs,
        )


def make_member(
    *,
    organization: Organization | None = None,
    email: str | None = None,
    password: str = "correct-horse-battery",
    role: str = "user",
    profile_kwargs: dict | None = None,
):
    """An organization, an account, its profile and its membership -- the whole leg."""

    organization = organization or make_organization()
    user = make_user(email=email, password=password)
    profile = make_profile(
        organization=organization,
        user=user,
        role=role,
        **(profile_kwargs or {}),
    )
    membership = make_membership(organization=organization, user=user, role=role)
    return organization, user, profile, membership
