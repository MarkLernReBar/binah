"""The source-management API: normal use, authority, CSRF, and failure reporting."""

from __future__ import annotations

import pytest
from django.test import Client

from connected_sources.models import SourceConnection

from .conftest import FakeItem, FakePage, json_patch, json_post, sign_in

SOURCES = "/api/v1/sources/"


def _create(client, world, provider="slack", locator="C0TEST123", token="xoxb-secret-token"):
    world.set_pages(provider, [FakePage(items=[FakeItem("1700000000.000100", "Pricing call notes")])])
    return json_post(
        client,
        SOURCES,
        {
            "provider": provider,
            "locator": locator,
            "label": "Team channel",
            "token": token,
            "share_with_workspace": True,
        },
    )


@pytest.mark.django_db(transaction=True)
def test_administrator_creates_lists_updates_and_syncs_a_source(providers, organizations):
    organization, _other = organizations
    admin = sign_in("api-admin", "admin", organization)

    created = _create(admin, providers)
    assert created.status_code == 201, created.content
    body = created.json()
    # The contract carries the two consents (sharing is required, model
    # assistance is optional and off) and the last run's model outcome, so a
    # client can tell "rule-based" from "the model was unavailable".
    assert set(body) == {
        "id",
        "provider",
        "locator",
        "label",
        "enabled",
        "share_with_workspace",
        "model_assisted",
        "model_state",
        "model_reason",
        "last_status",
        "last_count",
        "last_synced_at",
        "last_error",
    }
    assert body["share_with_workspace"] is True
    assert body["model_assisted"] is False
    assert body["provider"] == "slack"
    assert body["locator"] == "C0TEST123"
    assert body["enabled"] is True
    assert body["last_status"] == "never"
    # The credential is never echoed, not even a prefix of it.
    assert "xoxb-secret-token" not in created.content.decode()
    assert "xoxb" not in created.content.decode()

    listed = admin.get(SOURCES)
    assert listed.status_code == 200
    assert [row["id"] for row in listed.json()["connections"]] == [body["id"]]

    disabled = json_patch(admin, f"{SOURCES}{body['id']}/", {"enabled": False})
    assert disabled.status_code == 200, disabled.content
    assert disabled.json()["enabled"] is False

    refused = json_post(admin, f"{SOURCES}{body['id']}/sync/", {})
    assert refused.status_code == 409
    assert refused.json()["code"] == "source_disabled"

    enabled = json_patch(admin, f"{SOURCES}{body['id']}/", {"enabled": True})
    assert enabled.json()["enabled"] is True

    synced = json_post(admin, f"{SOURCES}{body['id']}/sync/", {})
    assert synced.status_code == 200, synced.content
    assert synced.json()["last_status"] == "succeeded"
    assert synced.json()["last_count"] == 1
    assert synced.json()["last_synced_at"] is not None


@pytest.mark.django_db(transaction=True)
def test_creation_requires_explicit_workspace_consent(providers, organizations):
    organization, _other = organizations
    admin = sign_in("consent-admin", "admin", organization)

    response = json_post(
        admin,
        SOURCES,
        {"provider": "slack", "locator": "C0TEST123", "token": "t", "share_with_workspace": False},
    )
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_source"

    missing = json_post(
        admin, SOURCES, {"provider": "slack", "locator": "C0TEST123", "token": "t"}
    )
    assert missing.status_code == 400


@pytest.mark.django_db(transaction=True)
def test_locator_is_validated_by_the_adapter(providers, organizations):
    organization, _other = organizations
    admin = sign_in("locator-admin", "admin", organization)

    response = json_post(
        admin,
        SOURCES,
        {"provider": "slack", "locator": "not-a-channel", "share_with_workspace": True},
    )
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_source"


@pytest.mark.django_db(transaction=True)
def test_duplicate_provider_and_locator_conflicts(providers, organizations):
    organization, _other = organizations
    admin = sign_in("dupe-admin", "admin", organization)
    assert _create(admin, providers).status_code == 201
    again = _create(admin, providers)
    assert again.status_code == 409
    assert again.json()["code"] == "source_conflict"


@pytest.mark.django_db(transaction=True)
def test_a_member_is_not_an_administrator_here(providers, organizations):
    organization, _other = organizations
    member = sign_in("plain-member", "user", organization)

    assert member.get(SOURCES).status_code == 403
    response = json_post(
        member,
        SOURCES,
        {"provider": "slack", "locator": "C0TEST123", "share_with_workspace": True},
    )
    assert response.status_code == 403


@pytest.mark.django_db(transaction=True)
def test_another_workspaces_administrator_cannot_reach_the_source(providers, organizations):
    organization, other = organizations
    admin = sign_in("owner-admin", "admin", organization)
    outsider = sign_in("outsider-admin", "admin", other)
    source_id = _create(admin, providers).json()["id"]

    assert outsider.get(SOURCES).json()["connections"] == []
    patched = json_patch(outsider, f"{SOURCES}{source_id}/", {"enabled": False})
    assert patched.status_code == 404
    synced = json_post(outsider, f"{SOURCES}{source_id}/sync/", {})
    assert synced.status_code == 404


@pytest.mark.django_db(transaction=True)
def test_unsafe_routes_require_the_session_csrf_token(providers, organizations):
    organization, _other = organizations
    admin = sign_in("csrf-admin", "admin", organization)
    # No X-CSRFToken header on the unsafe requests: DRF's session authentication
    # refuses both, so a cross-site page cannot add or re-key a source.
    assert admin.post(
        SOURCES,
        {"provider": "slack", "locator": "C0TEST123", "share_with_workspace": True},
        content_type="application/json",
    ).status_code == 403
    assert admin.patch(
        f"{SOURCES}00000000-0000-0000-0000-000000000000/",
        {"enabled": False},
        content_type="application/json",
    ).status_code == 403


@pytest.mark.django_db(transaction=True)
def test_anonymous_and_sessionless_clients_are_refused(organizations):
    organization, _other = organizations
    assert Client().get(SOURCES).status_code == 403


@pytest.mark.django_db(transaction=True)
def test_a_provider_failure_is_reported_not_raised(providers, organizations):
    organization, _other = organizations
    admin = sign_in("failure-admin", "admin", organization)
    source_id = _create(admin, providers).json()["id"]
    providers.fail_next = "rate_limited"

    response = json_post(admin, f"{SOURCES}{source_id}/sync/", {})
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["last_status"] == "failed"
    assert body["last_error"] == "rate_limited"
    assert "xoxb-secret-token" not in response.content.decode()


@pytest.mark.django_db(transaction=True)
def test_sync_rejects_a_non_empty_body(providers, organizations):
    organization, _other = organizations
    admin = sign_in("body-admin", "admin", organization)
    source_id = _create(admin, providers).json()["id"]
    response = json_post(admin, f"{SOURCES}{source_id}/sync/", {"force": True})
    assert response.status_code == 400


@pytest.mark.django_db(transaction=True)
def test_connection_rows_are_tenant_scoped_in_storage(providers, organizations):
    organization, other = organizations
    admin = sign_in("row-admin", "admin", organization)
    source_id = _create(admin, providers).json()["id"]

    from django.db import connection

    from .conftest import tenant

    with tenant(organization.id):
        assert SourceConnection.all_objects.using("default").filter(id=source_id).count() == 1

    # The policy itself is asserted unconditionally: row security is ENABLED and
    # FORCEd on this table, with the strict predicate (visible only when the bound
    # organization matches -- no "unbound means everything" arm).
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
            "WHERE oid = 'connected_sources_sourceconnection'::regclass"
        )
        enabled, forced = cursor.fetchone()
        assert enabled is True
        assert forced is True
        cursor.execute(
            "SELECT qual FROM pg_policies WHERE tablename = "
            "'connected_sources_sourceconnection'"
        )
        predicate = cursor.fetchone()[0]
        assert "current_setting('app.org_id'" in predicate
        assert "IS NULL" not in predicate, predicate

    # The behaviour behind it needs a role PostgreSQL does not exempt: a superuser
    # (and any BYPASSRLS role) ignores these policies, so an unbound read proving
    # nothing must be measured on a restricted role, which is a separate run.
    with connection.cursor() as cursor:
        cursor.execute("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user")
        exempt = cursor.fetchone()[0]
    if exempt:
        pytest.skip(
            "the connected role is exempt from row security; the unbound-read proof "
            "is measured on the restricted role (binah_reg_rw), not here"
        )
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM connected_sources_sourceconnection")
        assert cursor.fetchone()[0] == 0
