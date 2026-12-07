"""The pull loop: replay, continuation, mid-run revocation, and safe failure.

These tests drive ``sync.sync_connection`` directly (no HTTP) so each property can
be isolated: what the provider was asked for, what the checkpoint holds, and what
the receipts record.
"""

from __future__ import annotations

import pytest

from connected_sources import services, sync
from connected_sources.models import SourceConnection, SourceItemProposal
from organization_knowledge.services import WRITE_PERMISSION, KnowledgeRequestContext

from .conftest import FakeItem, FakePage, json_patch, sign_in, tenant
from . import conftest as helpers


def _context(organization) -> KnowledgeRequestContext:
    return KnowledgeRequestContext.from_system_principal(
        organization=str(organization.id),
        actor_id="system:connected-sources-test",
        permission_scope=(WRITE_PERMISSION,),
        purpose="Exercise the connected-source pull loop.",
        request_id="connected-sources:test",
        system_actor_reason="test",
    )


def _connection(organization, providers, *, provider="slack", locator="C0SYNC123", token="token-1"):
    return services.create_connection(
        organization_id=organization.id,
        provider=provider,
        locator=locator,
        label="Sync channel",
        token=token,
        share_with_workspace=True,
    )


def _reload(organization, connection_id) -> SourceConnection:
    with tenant(organization.id):
        return SourceConnection.all_objects.using("default").get(id=connection_id)


def _receipts(organization, connection_id) -> list[SourceItemProposal]:
    with tenant(organization.id):
        return list(
            SourceItemProposal.all_objects.using("default").filter(
                organization_id=organization.id, connection_id=connection_id
            )
        )


@pytest.mark.django_db(transaction=True)
def test_repeated_pull_of_unchanged_content_is_idempotent(providers, organizations):
    organization, _other = organizations
    # The provider re-delivers the same page: the second pull must recognise it
    # by content hash and propose nothing. (A provider that stops returning the
    # page is the OTHER case — nothing to compare — and is covered by the empty
    # page tests.)
    providers.set_pages(
        "slack",
        [
            FakePage(items=[FakeItem("a1", "Pricing notes")]),
            FakePage(items=[FakeItem("a1", "Pricing notes")]),
        ],
    )
    connection = _connection(organization, providers)

    with tenant(organization.id):
        first = sync.sync_connection(_context(organization), connection.id, max_pages=1)
    assert first.status in {"succeeded", "partial"}
    assert first.new_count == 1

    with tenant(organization.id):
        second = sync.sync_connection(_context(organization), connection.id, max_pages=1)
    assert second.status == "succeeded"
    assert second.new_count == 0
    assert second.unchanged_count == 1

    receipts = _receipts(organization, connection.id)
    assert len(receipts) == 1
    assert receipts[0].external_id == "a1"
    assert receipts[0].proposal_count == 1
    assert receipts[0].canonical_url == "https://example.test/item"
    # One provider call per pull, and the second pull used the stored cursor.
    assert [request["cursor"] for request in providers.requests] == [{}, {"page": 1}]


@pytest.mark.django_db(transaction=True)
def test_page_budget_leaves_a_continuation_cursor(providers, organizations):
    organization, _other = organizations
    providers.set_pages(
        "slack",
        [
            FakePage(items=[FakeItem("b1", "First page")], has_more=True),
            FakePage(items=[FakeItem("b2", "Second page")], has_more=False),
        ],
    )
    connection = _connection(organization, providers)

    with tenant(organization.id):
        first = sync.sync_connection(_context(organization), connection.id, max_pages=1)
    assert first.status == "partial"
    assert first.has_more is True
    assert first.new_count == 1
    assert _reload(organization, connection.id).cursor == {"page": 1}

    with tenant(organization.id):
        second = sync.sync_connection(_context(organization), connection.id, max_pages=1)
    assert second.status == "succeeded"
    assert second.new_count == 1
    assert _reload(organization, connection.id).cursor == {"page": 2}
    assert len(_receipts(organization, connection.id)) == 2


@pytest.mark.django_db(transaction=True)
def test_a_provider_failure_keeps_the_last_durable_checkpoint(providers, organizations):
    organization, _other = organizations
    providers.set_pages(
        "slack",
        [
            FakePage(items=[FakeItem("c1", "Landed page")], has_more=True),
            FakePage(items=[FakeItem("c2", "Never reached")]),
        ],
    )
    connection = _connection(organization, providers)

    with tenant(organization.id):
        first = sync.sync_connection(_context(organization), connection.id, max_pages=1)
    assert first.status == "partial"
    assert _reload(organization, connection.id).cursor == {"page": 1}

    providers.fail_next = "rate_limited"
    with tenant(organization.id):
        second = sync.sync_connection(_context(organization), connection.id)
    assert second.status == "failed"
    assert second.error == "rate_limited"
    row = _reload(organization, connection.id)
    assert row.last_status == "failed"
    assert row.last_error == "rate_limited"
    # The checkpoint did not move past the failed page.
    assert row.cursor == {"page": 1}
    # One item was proposed (the landed page), and only that one.
    assert len(_receipts(organization, connection.id)) == 1


@pytest.mark.django_db(transaction=True)
def test_credentials_are_rechecked_before_every_provider_call(providers, organizations):
    organization, _other = organizations
    providers.set_pages(
        "slack",
        [
            FakePage(items=[FakeItem("d1", "First")], has_more=True),
            FakePage(items=[FakeItem("d2", "Second")], has_more=True),
            FakePage(items=[FakeItem("d3", "Third")], has_more=False),
        ],
    )
    connection = _connection(organization, providers)
    rotated: list[str] = []

    def rotate_on_second_page(provider, locator):
        if len(providers.requests) == 2 and not rotated:
            services.update_connection(
                organization_id=organization.id,
                connection_id=connection.id,
                token="token-2",
            )
            rotated.append("done")

    providers.on_pull = rotate_on_second_page

    with tenant(organization.id):
        result = sync.sync_connection(_context(organization), connection.id)
    assert rotated == ["done"]
    # Page 2's proposals were made, but the run refused to write a checkpoint
    # under a credential the workspace replaced.
    assert result.status == "partial"
    assert result.error == "source_state_changed"
    row = _reload(organization, connection.id)
    assert row.cursor == {"page": 1}
    assert row.token_fingerprint != ""
    assert len(providers.requests) == 2


@pytest.mark.django_db(transaction=True)
def test_an_oversized_page_is_refused_rather_than_truncated(providers, organizations):
    organization, _other = organizations
    providers.set_pages(
        "slack",
        [FakePage(items=[FakeItem(f"bulk-{index}", f"Item {index}") for index in range(201)])],
    )
    connection = _connection(organization, providers)

    with tenant(organization.id):
        result = sync.sync_connection(_context(organization), connection.id)
    assert result.status == "failed"
    assert result.error == "page_too_large"
    assert _receipts(organization, connection.id) == []
    assert _reload(organization, connection.id).cursor == {}


@pytest.mark.django_db(transaction=True)
def test_an_item_without_a_canonical_url_is_counted_not_proposed(providers, organizations):
    organization, _other = organizations
    providers.set_pages(
        "slack",
        [
            FakePage(
                items=[
                    FakeItem("e1", "Good", url="https://example.test/good"),
                    FakeItem("e2", "No provenance", url="not-a-url"),
                ]
            )
        ],
    )
    connection = _connection(organization, providers)

    with tenant(organization.id):
        result = sync.sync_connection(_context(organization), connection.id)
    assert result.status == "partial"
    assert result.error == "invalid_item"
    assert result.new_count == 1
    assert [row.external_id for row in _receipts(organization, connection.id)] == ["e1"]


@pytest.mark.django_db(transaction=True)
def test_a_disabled_source_is_refused_before_any_call(providers, organizations):
    organization, _other = organizations
    providers.set_pages("slack", [FakePage(items=[FakeItem("f1")])])
    connection = _connection(organization, providers)
    services.update_connection(
        organization_id=organization.id, connection_id=connection.id, enabled=False
    )
    seen = len(providers.requests)

    from connected_sources.errors import SourceDisabled

    with tenant(organization.id):
        with pytest.raises(SourceDisabled):
            sync.sync_connection(_context(organization), connection.id)
    assert len(providers.requests) == seen


@pytest.mark.django_db(transaction=True)
def test_an_unreadable_credential_fails_without_crashing_the_run(providers, organizations):
    organization, _other = organizations
    providers.set_pages("slack", [FakePage(items=[FakeItem("g1")])])
    connection = _connection(organization, providers)
    # A ciphertext the configured key cannot open: the honest state after a
    # secret-key rotation. It must NOT read as "no credential".
    with tenant(organization.id):
        SourceConnection.all_objects.using("default").filter(id=connection.id).update(
            token_ciphertext="not-a-fernet-token"
        )

    with tenant(organization.id):
        result = sync.sync_connection(_context(organization), connection.id)
    assert result.status == "failed"
    assert result.error == "credential_unavailable"
    row = _reload(organization, connection.id)
    assert row.last_error == "credential_unavailable"
    assert providers.requests == []


@pytest.mark.django_db(transaction=True)
def test_the_scheduled_leaf_pulls_for_one_organization(providers, organizations):
    from connected_sources.tasks import run_scheduled_pull_for_organization

    organization, other = organizations
    providers.set_pages("slack", [FakePage(items=[FakeItem("h1", "Scheduled")])])
    connection = _connection(organization, providers)
    _connection(other, providers, locator="C0OTHERTENANT")

    summary = run_scheduled_pull_for_organization(organization_id=str(organization.id))
    assert summary["organization_id"] == str(organization.id)
    assert summary["connections"] == 1
    assert summary["proposed"] == 1
    assert summary["failed"] == 0
    assert _reload(organization, connection.id).last_status == "succeeded"
    # The other tenant's source was never asked for anything.
    assert all(request["locator"] == "C0SYNC123" for request in providers.requests)


@pytest.mark.django_db(transaction=True)
def test_sync_route_continues_from_the_stored_cursor(providers, organizations):
    """The HTTP sync is one bounded page, and a second press continues."""

    organization, _other = organizations
    providers.set_pages(
        "slack",
        [
            FakePage(items=[FakeItem("i1", "One")], has_more=True),
            FakePage(items=[FakeItem("i2", "Two")], has_more=False),
        ],
    )
    admin = sign_in("cursor-admin", "admin", organization)
    source_id = helpers.json_post(
        admin,
        "/api/v1/sources/",
        {
            "provider": "slack",
            "locator": "C0SYNC123",
            "token": "token-1",
            "share_with_workspace": True,
        },
    ).json()["id"]

    first = helpers.json_post(admin, f"/api/v1/sources/{source_id}/sync/", {}).json()
    assert first["last_status"] == "partial"
    assert first["last_count"] == 1
    second = helpers.json_post(admin, f"/api/v1/sources/{source_id}/sync/", {}).json()
    assert second["last_status"] == "succeeded"
    assert second["last_count"] == 1
    assert [request["cursor"] for request in providers.requests] == [{}, {"page": 1}]


@pytest.mark.django_db(transaction=True)
def test_rekeying_a_source_through_the_api_keeps_its_checkpoint(providers, organizations):
    organization, _other = organizations
    providers.set_pages("slack", [FakePage(items=[FakeItem("j1")])])
    admin = sign_in("rekey-admin", "admin", organization)
    source_id = helpers.json_post(
        admin,
        "/api/v1/sources/",
        {
            "provider": "slack",
            "locator": "C0SYNC123",
            "token": "old-token",
            "share_with_workspace": True,
        },
    ).json()["id"]
    helpers.json_post(admin, f"/api/v1/sources/{source_id}/sync/", {})

    patched = json_patch(admin, f"/api/v1/sources/{source_id}/", {"token": "new-token"})
    assert patched.status_code == 200
    body = patched.json()
    assert body["last_count"] == 1
    assert body["last_error"] == ""
    assert "new-token" not in patched.content.decode()
    # The cursor belongs to the locator, not the credential, so it survives.
    assert _reload(organization, source_id).cursor == {"page": 1}
