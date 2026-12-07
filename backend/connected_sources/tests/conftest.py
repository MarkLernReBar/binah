"""Test doubles and real-authority helpers for the connected-sources surface.

The provider adapters are a SIBLING delivery, so nothing here imports a local
copy of them: the fixture installs a fake ``connected_sources.providers`` module
in ``sys.modules`` for the duration of one test. That is also the proof that the
integration seam has exactly one entry point — if the package reached the
adapters by any other route, these tests would have no adapters and fail.

Sign-in goes through the real session endpoint with CSRF enforced, the same way
the workspace acceptance tests do, because source authority (live administrator
membership) is precisely what several of these tests are about.
"""

from __future__ import annotations

import sys
import types
from contextlib import contextmanager
from datetime import datetime, timezone as dt_timezone
from typing import Any

import pytest
from django.db import transaction
from django.test import Client

from tenancy.context import organization_scope
from tenancy.rls import bind_organization_session
from users.models import Membership, Organization, User, UserProfile

PASSWORD = "local-test-password-2026"


@contextmanager
def tenant(organization_id: Any):
    """Bind the ambient tenant AND the database policy for a direct call."""

    with organization_scope(organization_id=str(organization_id)):
        with transaction.atomic():
            bind_organization_session(str(organization_id), using="default")
            yield


def json_post(client: Client, url: str, data: Any):
    return client.post(
        url,
        data,
        content_type="application/json",
        HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value,
    )


def json_patch(client: Client, url: str, data: Any):
    return client.patch(
        url,
        data,
        content_type="application/json",
        HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value,
    )


def sign_in(name: str, role: str, organization: Organization) -> Client:
    """A session-authenticated client for one organization and role."""

    user = User.objects.create_user(username=name, password=PASSWORD)
    UserProfile.objects.create(user=user, organization=organization, role=role)
    Membership.objects.create(user=user, organization=organization, role=role)
    client = Client(enforce_csrf_checks=True)
    assert client.get("/api/session/").json() == {"authenticated": False}
    response = json_post(
        client, "/api/session/login/", {"username": name, "password": PASSWORD}
    )
    assert response.status_code == 200, response.content
    return client


# ---------------------------------------------------------------------------
# the fake adapter module
# ---------------------------------------------------------------------------


class FakeProviderError(Exception):
    """The adapter's own error type, with the contract's safe ``.code``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class FakeItem:
    def __init__(
        self,
        external_id: str,
        title: str = "",
        text: str = "",
        url: str = "https://example.test/item",
        changed_at: datetime | None = None,
    ) -> None:
        self.external_id = external_id
        self.title = title or external_id
        self.text = text or self.title
        self.url = url
        self.changed_at = changed_at or datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt_timezone.utc)


class FakePage:
    def __init__(self, items=(), cursor: dict | None = None, has_more: bool = False) -> None:
        self.items = tuple(items)
        self.cursor = dict(cursor or {})
        self.has_more = has_more


class ProviderWorld:
    """A scripted provider: pages by cursor, recorded calls, injectable failures."""

    def __init__(self) -> None:
        self.pages: dict[str, list[FakePage]] = {}
        self.requests: list[dict[str, Any]] = []
        self.fail_next: str | None = None
        self.on_pull: Any = None

    def set_pages(self, provider: str, pages: list[FakePage]) -> None:
        self.pages[provider] = pages

    def validate_locator(self, provider: str, locator: str) -> str:
        text = str(locator or "").strip()
        if provider == "slack":
            if not text.startswith("C") or not text[1:].isalnum():
                raise FakeProviderError("invalid_locator")
            return text
        if provider == "hubspot":
            if not text.isdigit():
                raise FakeProviderError("invalid_locator")
            return text
        if provider == "github":
            owner, _, repo = text.partition("/")
            if not owner or not repo or " " in text:
                raise FakeProviderError("invalid_locator")
            return text
        raise FakeProviderError("unsupported_provider")

    def pull_page(self, provider: str, locator: str, token: str, cursor: dict) -> FakePage:
        self.requests.append(
            {"provider": provider, "locator": locator, "token": token, "cursor": dict(cursor)}
        )
        if self.on_pull is not None:
            self.on_pull(provider, locator)
        if self.fail_next is not None:
            code, self.fail_next = self.fail_next, None
            raise FakeProviderError(code)
        pages = self.pages.get(provider) or [FakePage()]
        index = int((cursor or {}).get("page", 0))
        if index >= len(pages):
            return FakePage(items=(), cursor=dict(cursor or {}), has_more=False)
        page = pages[index]
        return FakePage(
            items=page.items,
            cursor={"page": index + 1},
            has_more=index + 1 < len(pages),
        )


@pytest.fixture
def providers(monkeypatch):
    """Install a fake ``connected_sources.providers`` for one test."""

    world = ProviderWorld()
    module = types.ModuleType("connected_sources.providers")
    module.ProviderError = FakeProviderError
    module.validate_locator = world.validate_locator
    module.pull_page = world.pull_page
    module.FakeItem = FakeItem
    module.FakePage = FakePage
    monkeypatch.setitem(sys.modules, "connected_sources.providers", module)
    return world


@pytest.fixture
def organizations():
    return (
        Organization.objects.create(name="Alder Works", slug="alder-works"),
        Organization.objects.create(name="Birch Works", slug="birch-works"),
    )
