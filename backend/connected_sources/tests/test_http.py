"""The connected-source routes over real HTTP: consent, authority, and honesty.

Real DRF views, real URL routing, real permission classes and real tenant scope.
The provider seam is a queue of pages, so a sync here proves what the route
returns after a real pull without opening a socket.
"""

from __future__ import annotations

import uuid

import pytest
from rest_framework.test import APIClient

from connected_sources import sync
from organization_knowledge.schedule_families import DREAMING_UTC_HOUR
from connected_sources.models import SourceConnection
from connected_sources.tests.support import FakeAdapter, install_adapter, item, page
from tenancy.context import clear_current_organization, set_current_organization_id
from users.models import Membership, Organization, User, UserProfile

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.override_settings(TENANT_RLS_ENABLED=True),
]

BASE = "/api/v1/sources/"


def _user(org, role, label):
    sfx = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        username=f"{label}-{sfx}", email=f"{label}-{sfx}@example.com", password="x-pass-12345"
    )
    UserProfile.objects.create(user=user, organization=org, role=role)
    Membership.objects.create(organization=org, user=user, role=role, is_active=True)
    return user


def _client(user, org):
    set_current_organization_id(str(org.id))
    client = APIClient(enforce_csrf_checks=False)
    client.force_login(user)
    session = client.session
    session["org_id"] = str(org.pk)
    session.save()
    return client


@pytest.fixture
def world():
    org = Organization.objects.create(name="Sources", slug=f"sources-{uuid.uuid4().hex[:8]}")
    other = Organization.objects.create(name="Other", slug=f"other-{uuid.uuid4().hex[:8]}")
    w = {
        "org": org,
        "other": other,
        "admin": _user(org, "admin", "admin"),
        "member": _user(org, "user", "member"),
        "admin_other": _user(other, "admin", "admin-other"),
    }
    yield w
    clear_current_organization()


def _create(client, **body):
    payload = {
        "provider": "github",
        "locator": "acme/widgets",
        "share_with_workspace": True,
    }
    payload.update(body)
    return client.post(BASE, payload, format="json")


def test_creating_a_source_requires_explicit_sharing_consent(world):
    client = _client(world["admin"], world["org"])
    response = client.post(
        BASE, {"provider": "github", "locator": "acme/widgets"}, format="json"
    )
    assert response.status_code == 400
    assert "explicitly confirmed" in response.json()["detail"]


def test_model_assistance_defaults_to_off_and_can_be_opted_into_later(world):
    client = _client(world["admin"], world["org"])
    created = _create(client)
    assert created.status_code == 201, created.content
    body = created.json()
    assert body["model_assisted"] is False
    assert body["share_with_workspace"] is True

    connection_id = body["id"]
    patched = client.patch(
        f"{BASE}{connection_id}/", {"model_assisted": True}, format="json"
    )
    assert patched.status_code == 200, patched.content
    assert patched.json()["model_assisted"] is True

    listed = client.get(BASE)
    assert listed.status_code == 200
    payload = listed.json()
    assert payload["connections"][0]["model_assisted"] is True
    # The consent sentence the form must show is served, not hard-coded client-side.
    assert "can incur charges" in payload["model_assist_consent"]
    assert "decision and extraction providers" in payload["model_assist_consent"]


def test_a_patch_changing_two_settings_at_once_is_refused(world):
    client = _client(world["admin"], world["org"])
    connection_id = _create(client).json()["id"]
    response = client.patch(
        f"{BASE}{connection_id}/", {"enabled": False, "model_assisted": True}, format="json"
    )
    assert response.status_code == 400


def test_a_member_cannot_read_or_create_sources(world):
    client = _client(world["member"], world["org"])
    assert client.get(BASE).status_code == 403
    assert _create(client).status_code == 403


def test_another_workspace_cannot_reach_this_source(world):
    client = _client(world["admin"], world["org"])
    connection_id = _create(client).json()["id"]

    outsider = _client(world["admin_other"], world["other"])
    assert outsider.get(BASE).json()["connections"] == []
    assert outsider.patch(
        f"{BASE}{connection_id}/", {"enabled": False}, format="json"
    ).status_code == 404


def test_a_sync_route_answers_with_the_connection_it_actually_pulled(world, monkeypatch):
    client = _client(world["admin"], world["org"])
    connection_id = _create(client, model_assisted=True).json()["id"]
    install_adapter(
        monkeypatch,
        FakeAdapter(pages=[page([item("1")], cursor={"a": 1})], calls=[]),
    )

    response = client.post(f"{BASE}{connection_id}/sync/", {}, format="json")

    assert response.status_code == 200, response.content
    body = response.json()
    assert body["last_status"] == SourceConnection.Status.SUCCEEDED
    assert body["last_count"] == 1
    # A manual sync runs without a model budget, and says so rather than
    # silently classifying by rules while claiming model assistance.
    assert body["model_state"] == "budget"


def test_a_failed_pull_is_reported_not_hidden(world, monkeypatch):
    client = _client(world["admin"], world["org"])
    connection_id = _create(client).json()["id"]

    class Failing:
        from connected_sources.providers import ProviderError as ProviderError

        def validate_locator(self, locator):
            return locator

        def pull_page(self, *_args, **_kwargs):
            raise Failing.ProviderError("rate_limited", "slow down", retry_after=30)

    from connected_sources import integration

    monkeypatch.setattr(integration, "adapter_module", lambda: Failing())

    response = client.post(f"{BASE}{connection_id}/sync/", {}, format="json")

    assert response.status_code == 200, response.content
    body = response.json()
    assert body["last_status"] == SourceConnection.Status.FAILED
    assert body["last_error"] == "rate_limited"


def test_the_dreaming_settings_route_is_the_domains_and_truthful(world):
    """One switch, one implementation: the domain route, not a copy in this app."""

    client = _client(world["admin"], world["org"])
    url = "/api/v1/organization-knowledge/brain/dreaming/settings/"
    read = client.get(url)
    assert read.status_code == 200, read.content
    payload = read.json()
    assert payload["enabled"] is False
    assert 0 <= payload["utc_hour"] <= 23

    written = client.patch(url, {"enabled": True}, format="json")
    assert written.status_code == 200
    assert written.json()["enabled"] is True
    assert written.json()["utc_hour"] == DREAMING_UTC_HOUR
    readback = client.get(url).json()
    assert readback["enabled"] is True

    # The switch is the flag the nightly family actually reads, so enabling it
    # admits next night's run — proven here rather than implied by the write.
    from organization_knowledge.schedule_families import _dreaming_candidate_rows

    world["org"].refresh_from_db()
    assert list(_dreaming_candidate_rows(world["org"], "default"))

    disabled = client.patch(url, {"enabled": False}, format="json")
    assert disabled.status_code == 200
    world["org"].refresh_from_db()
    assert list(_dreaming_candidate_rows(world["org"], "default")) == []
