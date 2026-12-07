"""Fixtures for the connected-source tests: a tenant, a connection, fake pages.

Nothing here reads a credential file, opens a socket or calls a paid provider.
The provider seam is replaced by a module-like object whose ``pull_page`` answers
from a queue, so the sync is exercised against real adapter OUTPUT SHAPES while
no request leaves the process.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

import contextlib

from django.db import transaction

from connected_sources import integration, secrets
from connected_sources.models import SourceConnection
from organization_knowledge.services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeRequestContext,
)
from tenancy.context import (
    clear_current_organization,
    get_current_organization_id,
    set_current_organization_id,
)
from tenancy.rls import bind_organization_session
from users.models import Organization


@contextlib.contextmanager
def bound(organization_id: Any):
    """Bind one organization for BOTH the ambient scope and the database policy.

    These tables carry the strict, FORCE row-level security policy, so a direct
    read or write outside a bound transaction sees nothing and can insert nothing.
    A test that touches the tables directly therefore has to bind exactly the way
    the product does, or it is testing a connection the product never uses.
    """

    previous = get_current_organization_id()
    set_current_organization_id(organization_id)
    try:
        with transaction.atomic():
            bind_organization_session(str(organization_id), using="default")
            yield
    finally:
        # RESTORE, do not clear: the surrounding test keeps its own ambient tenant.
        if previous is None:
            clear_current_organization()
        else:
            set_current_organization_id(previous)


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


def item(
    external_id: str,
    *,
    title: str | None = None,
    text: str | None = None,
    url: str | None = None,
    changed_at: datetime | None = None,
) -> Any:
    from connected_sources.providers import SourceItem as ProviderItem

    return ProviderItem(
        external_id=external_id,
        title=title or f"Item {external_id}",
        text=text if text is not None else f"Text for {external_id}.",
        url=url or f"https://example.test/{external_id}",
        changed_at=changed_at or utc(2026, 1, 5, 10, 0, 0),
    )


@dataclass
class FakeAdapter:
    """A provider module whose pages are queued by the test."""

    pages: list[Any]
    calls: list[tuple[str, str, dict[str, Any]]]
    on_pull: Any = None

    def pull_page(self, provider, locator, token, cursor=None, **_kwargs):
        self.calls.append((provider, locator, dict(cursor or {})))
        if self.on_pull is not None:
            self.on_pull()
        if not self.pages:
            raise AssertionError("the sync asked for more pages than the test queued")
        return self.pages.pop(0)

    def validate_locator(self, locator):
        return locator


def page(items: Iterable[Any], *, cursor: dict[str, Any] | None = None, has_more: bool = False):
    from connected_sources.providers import PullPage as ProviderPage

    return ProviderPage(items=tuple(items), cursor=dict(cursor or {}), has_more=has_more)


class TenantFixture:
    """One organization, one request context, and helpers for connections."""

    def __init__(self, name: str = "Connected") -> None:
        suffix = uuid.uuid4().hex[:8]
        self.organization = Organization.objects.create(
            name=name, slug=f"conn-{suffix}"
        )
        set_current_organization_id(self.organization.id)

    def close(self) -> None:
        clear_current_organization()

    def context(self) -> KnowledgeRequestContext:
        return KnowledgeRequestContext.from_system_principal(
            organization=self.organization.id,
            actor_id="system:connected-sources-tests",
            permission_scope=(READ_PERMISSION, WRITE_PERMISSION),
            purpose="connected source tests",
            request_id=f"connected-sources-test:{uuid.uuid4()}",
            system_actor_reason="deterministic connected-source test",
        )

    def connection(
        self,
        *,
        provider: str = "hubspot",
        locator: str | None = None,
        token: str = "pat-test-only",
        model_assisted: bool = False,
        share_with_workspace: bool = True,
    ) -> SourceConnection:
        ciphertext, fingerprint = secrets.seal(token)
        set_current_organization_id(self.organization.id)
        with bound(self.organization.id):
            return SourceConnection.objects.create(
                organization=self.organization,
                provider=provider,
                locator=locator or f"pipeline-{uuid.uuid4().hex[:6]}",
                label=f"{provider} source",
                enabled=True,
                share_with_workspace=share_with_workspace,
                model_assisted=model_assisted,
                token_ciphertext=ciphertext,
                token_fingerprint=fingerprint,
                cursor={},
            )


def install_adapter(monkeypatch, adapter: FakeAdapter) -> None:
    """Point the integration seam at ``adapter`` for one test."""

    monkeypatch.setattr(integration, "adapter_module", lambda: adapter)
