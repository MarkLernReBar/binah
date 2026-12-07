"""Test factories for the trainer and learning-support slices.

Written here rather than imported from ``users/tests/factories.py``: a slice that
proves itself against another slice's test internals breaks when that slice's
tests are refactored, and the four rows needed here are four lines each.

Writes go through ``all_objects`` where the scoped manager would otherwise refuse
a row for a non-ambient organization — the same escape the product uses for
authorization reads, and for the same reason: the organization is an explicit
predicate here, not ambient context.
"""

from __future__ import annotations

import itertools
import uuid

from django.contrib.auth.models import User

from context_profiles.models import ContextProfile
from users.models import Membership, Organization, UserProfile

_counter = itertools.count(1)


def make_organization(*, name: str | None = None, slug: str | None = None, **kwargs) -> Organization:
    n = next(_counter)
    return Organization.objects.create(
        name=name or f"Org {n}",
        slug=slug or f"org-{n}-{uuid.uuid4().hex[:6]}",
        **kwargs,
    )


def make_user(*, email: str | None = None, **kwargs) -> User:
    n = next(_counter)
    email = email or f"user-{n}-{uuid.uuid4().hex[:6]}@example.test"
    return User.objects.create_user(username=email, email=email, password="test-pass", **kwargs)


def make_member(
    *,
    organization: Organization,
    role: str = "admin",
    user: User | None = None,
    email: str | None = None,
) -> User:
    """A user with a profile in ``organization`` AND an active membership row.

    The membership row is not optional decoration: ``resolve_actor_platform_role``
    reads ``Membership`` only, so a profile without one resolves NO role and every
    trainer endpoint answers 403. A factory that skipped it would produce tests
    that pass for the wrong reason.
    """

    user = user or make_user(email=email)
    UserProfile.all_objects.create(organization=organization, user=user, role=role)
    Membership.all_objects.create(
        organization=organization,
        user=user,
        role=role,
        is_active=True,
    )
    return user


def make_profile(
    *,
    organization: Organization,
    name: str = "Calibration Profile",
    slug: str | None = None,
    is_default: bool = True,
    **kwargs,
) -> ContextProfile:
    return ContextProfile.all_objects.create(
        organization=organization,
        name=name,
        slug=slug or f"calibration-{uuid.uuid4().hex[:8]}",
        profile_type=kwargs.pop("profile_type", "segment"),
        is_default=is_default,
        **kwargs,
    )


def set_review_status(profile: ContextProfile, status: str) -> ContextProfile:
    """Set ``trainer_review_status`` without going through a review decision."""

    overrides = dict(profile.source_overrides or {})
    overrides["trainer_review_status"] = status
    profile.source_overrides = overrides
    profile.save(update_fields=["source_overrides", "updated_at"])
    return profile
