"""Shared fixtures for the extracted Context Profiles tests.

Deliberately small. The source suite's root ``conftest.py`` carries dozens of
fixtures for the host product; this app needs three, and each one is defined
here rather than inherited so the extraction stays runnable on its own.

Actors are minted by the tests that gate on authority, not by a shared fixture:
every gated call site resolves ``Membership.role``, so a shared actor would let
one test's role decision leak into another through a cached related object.
"""

from __future__ import annotations

import pytest

from users.models import Organization


@pytest.fixture
def organization(db) -> Organization:
    """The tenant every test acts for."""

    return Organization.objects.create(
        name="Test Organization",
        slug="test-org",
        settings={
            "email_daily_limit": 100,
            "default_sender_email": "test@example.com",
            "timezone": "America/New_York",
        },
    )


@pytest.fixture
def organization_two(db) -> Organization:
    """A second tenant, for the isolation tests."""

    return Organization.objects.create(
        name="Another Organization",
        slug="another-org",
        settings={
            "email_daily_limit": 50,
            "timezone": "America/Los_Angeles",
        },
    )


@pytest.fixture
def api_client():
    """An unauthenticated DRF client; tests authenticate it themselves."""

    from rest_framework.test import APIClient

    return APIClient()


@pytest.fixture
def actor(db):
    """A plain Django user, for tests that only need an FK filler.

    Deliberately NOT a role-bearing actor: every authority test mints its own
    user plus ``UserProfile``/``Membership`` pair, because ``Membership.role`` is
    the only authority and a shared actor would let one test's role decision
    reach another through a cached related object.
    """

    from django.contrib.auth.models import User

    return User.objects.create_user("fixture-actor", "fixture-actor@example.com", "pw")
