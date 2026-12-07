"""Fixtures for this app's suite: real people, real membership, real accepted pages.

Two deliberate choices:

* People, roles and organizations come from ``users.tests.factories``. The role
  authority is ``users.access_roles`` over ``users.Membership``, and a fixture that
  built its own idea of a member would test that idea instead of the product's.
* Accepted knowledge is seeded through the governed write door
  (``brain_review.propose_page``) and then accepted with a direct status update.
  The shortcut is in the FIXTURE only, and it is labelled: this suite tests what a
  read may serve, not the review workflow, which the Knowledge app's own suite
  proves. A page whose acceptance path this suite re-implemented would be a second
  definition of "accepted".
"""

from __future__ import annotations

import uuid

import pytest
from django.contrib.auth.models import User

from users.tests.factories import make_member

from organization_knowledge.services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeRequestContext,
)
from organization_knowledge.models import BrainClaim, BrainPage

PASSWORD = "correct-horse-battery"


@pytest.fixture
def org_member(db):
    """``(organization, user, profile, membership)`` for an ordinary member."""

    return make_member(email=f"member-{uuid.uuid4().hex[:8]}@example.test", role="user")


@pytest.fixture
def org_admin(db):
    return make_member(email=f"admin-{uuid.uuid4().hex[:8]}@example.test", role="admin")


@pytest.fixture
def org_viewer(db):
    return make_member(email=f"viewer-{uuid.uuid4().hex[:8]}@example.test", role="viewer")


@pytest.fixture
def caused_scope(org_member):
    """A read scope for a member, built the way the view builds it."""

    from knowledge_assistant.scope import resolve_assistant_scope

    organization, user, _profile, _membership = org_member
    return resolve_assistant_scope(organization=organization, user=user)


@pytest.fixture
def write_context(org_member):
    """The trusted context the governed write door requires.

    Bound to the SAME organization as ``org_member`` on purpose: the client in the
    API tests signs in as that member, and a fixture that seeded another tenant's
    knowledge would make every "it was cited" assertion test nothing.
    """

    organization, user, _profile, _membership = org_member
    return KnowledgeRequestContext._build(
        organization=organization,
        actor_id=f"user:{user.pk}",
        permission_scope=(READ_PERMISSION, WRITE_PERMISSION),
        purpose="knowledge_assistant_tests_seed",
        request_id=f"seed:{uuid.uuid4().hex}",
    )


def seed_accepted_page(
    *,
    context: KnowledgeRequestContext,
    title: str,
    statement: str,
    page_type: str = "company-description",
    body: str = "",
    accept: bool = True,
) -> BrainPage:
    """Create one page through the governed propose door, then mark it accepted.

    ``accept=False`` leaves it proposed, which is what a test that checks
    proposals are not served needs.
    """

    from django.utils import timezone

    from tenancy.context import organization_scope

    from organization_knowledge import brain_review

    with organization_scope(organization_id=str(context.organization_id)):
        created = brain_review.propose_page(
            context,
            page_type=page_type,
            title=title,
            slug=f"{uuid.uuid4().hex[:10]}-{title.lower().replace(' ', '-')[:40]}",
            body=body or statement,
            as_of=timezone.now(),
            author_kind="member",
            author_ref=f"user:{context.actor_id.removeprefix('user:')}",
            folder="general",
            claims=[
                {
                    "text": statement,
                    "source_ref": "test:seed",
                    "observed_at": timezone.now(),
                    "confidence": "high",
                }
            ],
        )
    page = BrainPage.all_objects.get(id=created["page_id"])
    if accept:
        # FIXTURE SHORTCUT: see the module docstring. The lexically governed
        # acceptance is a review decision; this suite only needs the state.
        BrainPage.all_objects.filter(id=page.id).update(status=BrainPage.Status.ACCEPTED)
        BrainClaim.all_objects.filter(page_id=page.id).update(status=BrainClaim.Status.ACCEPTED)
        page.refresh_from_db()
    return page


def sign_in(client, *, username: str, password: str = PASSWORD):
    """Sign in over the real session endpoint, so the tenant middleware runs.

    The standalone identity posts ``username`` (this build has no email-only
    sign-in), and the response mints the session claim the tenant middleware
    verifies on every later request.
    """

    response = client.post(
        "/api/session/login/",
        {"username": username, "password": password},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    return client


def make_unrelated_user(db) -> User:
    """An authenticated account that belongs to no organization at all."""

    return User.objects.create_user(
        username=f"orphan-{uuid.uuid4().hex[:8]}@example.test",
        email=f"orphan-{uuid.uuid4().hex[:8]}@example.test",
        password=PASSWORD,
    )


__all__ = [
    "PASSWORD",
    "make_unrelated_user",
    "seed_accepted_page",
    "sign_in",
]
