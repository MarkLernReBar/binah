"""The connected cycle, end to end, through the product's own doors.

One test drives the whole promise of this build with no mocks at the seams that
matter:

1. an administrator creates two sources in HTTP (Slack and HubSpot), each backed
   by its **real adapter** and its own independent fake transport;
2. a sync pulls one bounded page from each, and a second sync of unchanged
   content proposes nothing;
3. a real reviewer previews and accepts both proposals through the review API;
4. an ordinary member reads both accepted pages and their provenance, which
   resolves back to the original provider objects (external id + canonical URL);
5. an administrator turns the nightly review on in HTTP, the **registered**
   schedule family builds its payload at its controlled due time, and the real
   Celery task entry runs that night;
6. the persisted nightly report carries a non-empty cross-source relationship
   naming exactly those two records, and the same night replayed returns its
   stored receipt instead of proposing again;
7. a foreign workspace sees none of it.

Provider credentials never appear in a response or a log line. No model is
called: the connected classification is a fixed table, and the optional phrasing
provider refuses (recording "unavailable") because this workspace has no model.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone as dt_timezone

import pytest
from django.db import connection
from django.test import Client

from connected_sources import providers as providers_pkg
from connected_sources.providers.tests.fakes import FakeTransport, json_response
from organization_knowledge.consolidation import CONSOLIDATION_TASK_NAME
from organization_knowledge.dreaming import dreaming_context, latest_nightly_report, nightly_report
from organization_knowledge.models import BrainClaim, BrainPage, BrainReviewDecision
from organization_knowledge.schedule_families import DREAMING_SCHEDULE_FAMILY
from organization_knowledge.services import READ_PERMISSION, KnowledgeRequestContext
from task_outbox.schedule_registry import due_rows_for_family
from tenancy.context import clear_current_organization, set_current_organization_id
from users.models import Membership, Organization, User, UserProfile

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.override_settings(TENANT_RLS_ENABLED=True),
]

SOURCES = "/api/v1/sources/"
BRAIN = "/api/v1/organization-knowledge/brain/"
PROVENANCE = "/api/v1/organization-knowledge/page-provenance/"
SETTINGS = BRAIN + "dreaming/settings/"

PASSWORD = "local-cycle-password-2026"
SLACK_CHANNEL = "C0CYCLE01"
HUBSPOT_PIPELINE = "6264519"
SLACK_TOKEN = "xoxb-cycle-secret-token"
HUBSPOT_TOKEN = "pat-cycle-secret-token"
NIGHT = date(2026, 12, 5)
DUE_AT = datetime(2026, 12, 5, 2, 0, tzinfo=dt_timezone.utc)

SLACK_TITLE = "Northwind analytics pricing objection"
SLACK_TEXT = (
    "Northwind analytics pricing objection: procurement said per seat pricing is "
    "too high for the analytics rollout."
)
HUBSPOT_TITLE = "Northwind analytics renewal"
HUBSPOT_AMOUNT = "12000"


# ---------------------------------------------------------------------------
# real-adapter transports (no sockets)
# ---------------------------------------------------------------------------


def _slack_transport() -> FakeTransport:
    """The three documented Slack calls a first page makes."""

    return FakeTransport(
        json_response(
            {"ok": True, "url": "https://northwind.slack.com/", "team_id": "T0CYCLE", "user": "bot"}
        ),
        json_response(
            {
                "ok": True,
                "channel": {
                    # The full metadata the adapter requires before it reads a
                    # channel: every "is this private/shared/other kind" field
                    # affirmatively false, and the app a member.
                    "id": SLACK_CHANNEL,
                    "name": "cycle",
                    "is_channel": True,
                    "is_private": False,
                    "is_im": False,
                    "is_mpim": False,
                    "is_group": False,
                    "is_ext_shared": False,
                    "is_org_shared": False,
                    "is_pending_ext_shared": False,
                    "is_shared": False,
                    "is_member": True,
                },
            }
        ),
        json_response(
            {
                "ok": True,
                "messages": [
                    {
                        "type": "message",
                        "user": "U0CYCLE",
                        "text": SLACK_TEXT,
                        "ts": "1764892800.000100",
                    }
                ],
                "has_more": False,
            }
        ),
    )


def _hubspot_transport() -> FakeTransport:
    """The two documented HubSpot calls a first page makes."""

    return FakeTransport(
        json_response(
            {
                "results": [
                    {
                        "id": HUBSPOT_PIPELINE,
                        "label": "Renewals",
                        "stages": [{"id": "appointmentscheduled"}],
                    }
                ]
            }
        ),
        # The account-details scope is usually absent from a private-app token;
        # the adapter treats that refusal as "no verified portal" and cites the
        # record's own API URL instead. This is that normal path.
        json_response({"status": "error", "category": "MISSING_SCOPES"}, status=403),
        json_response(
            {
                "results": [
                    {
                        "id": "987",
                        "properties": {
                            "dealname": HUBSPOT_TITLE,
                            "dealstage": "appointmentscheduled",
                            "pipeline": HUBSPOT_PIPELINE,
                            "amount": HUBSPOT_AMOUNT,
                            "closedate": "2026-02-01",
                            "hs_lastmodifieddate": "1764892805000",
                        },
                    }
                ],
                "total": 1,
            }
        ),
    )


@pytest.fixture
def provider_transports(monkeypatch):
    """Route the adapter seam to the REAL adapter modules with fake transports.

    The service calls ``connected_sources.providers.pull_page(provider, locator,
    token, cursor)``. Each provider gets its own queued transport, so Slack and
    HubSpot are independent fixtures and neither sees the other's requests.
    """

    queues = {
        "slack": [_slack_transport(), _slack_transport()],
        "hubspot": [_hubspot_transport(), _hubspot_transport()],
    }
    used: list[str] = []

    def routed_pull_page(provider, locator, token, cursor=None, *, transport=None):
        module = getattr(providers_pkg, provider)
        used.append(provider)
        return module.pull_page(locator, token, cursor or {}, transport=queues[provider].pop(0))

    monkeypatch.setattr(providers_pkg, "pull_page", routed_pull_page)
    return {"queues": queues, "used": used}


# ---------------------------------------------------------------------------
# the workspace and its clients
# ---------------------------------------------------------------------------


def _user(organization: Organization, label: str, role: str) -> User:
    suffix = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        username=f"{label}-{suffix}", email=f"{label}-{suffix}@example.com", password=PASSWORD
    )
    UserProfile.objects.create(user=user, organization=organization, role=role)
    Membership.objects.create(organization=organization, user=user, role=role, is_active=True)
    return user


def _sign_in(name: str, password: str) -> Client:
    client = Client(enforce_csrf_checks=True)
    client.get("/api/session/")
    response = _post(client, "/api/session/login/", {"username": name, "password": password})
    assert response.status_code == 200, response.content
    return client


def _post(client: Client, url: str, data):
    return client.post(
        url, data, content_type="application/json", HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value
    )


def _patch(client: Client, url: str, data):
    return client.patch(
        url, data, content_type="application/json", HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value
    )


@pytest.fixture
def world():
    home = Organization.objects.create(name="Cycle Works", slug=f"cycle-{uuid.uuid4().hex[:8]}")
    foreign = Organization.objects.create(name="Other Works", slug=f"other-{uuid.uuid4().hex[:8]}")
    admin = _user(home, "cycle-admin", "admin")
    member = _user(home, "cycle-member", "user")
    outsider = _user(foreign, "other-admin", "admin")
    yield {
        "home": home,
        "foreign": foreign,
        "admin": admin,
        "member": member,
        "outsider": outsider,
    }
    clear_current_organization()


def _admin_client(user: User) -> Client:
    return _sign_in(user.get_username(), PASSWORD)


def _accept(client: Client, slug: str) -> None:
    queue = client.get(f"{BRAIN}review-queue/").json()
    page_id = next(page["page_id"] for page in queue["pages"] if page["slug"] == slug)
    preview = client.get(f"{BRAIN}review-queue/preview/", {"page_id": page_id})
    assert preview.status_code == 200, preview.content
    body = preview.json()
    decision = _post(
        client,
        f"{BRAIN}review-queue/decision/",
        {
            "decision": "accept",
            "page_id": page_id,
            "preview_token": body["preview_token"],
            "base_version": body["base"]["version"],
        },
    )
    assert decision.status_code == 200, decision.content


def _proposed_slug(client: Client, provider: str) -> str:
    """The proposed page whose claim carries this provider's provenance."""

    wanted = f":{provider}:"
    queue = client.get(f"{BRAIN}review-queue/").json()
    for page in queue["pages"]:
        if any(
            claim["source_ref"].startswith("connected-source:")
            and wanted in claim["source_ref"]
            for claim in page["claims"]
        ):
            return page["slug"]
    raise AssertionError(f"no proposed page from {provider}: {queue['pages']}")


def _create_source(client: Client, provider: str, locator: str, token: str) -> str:
    created = _post(
        client,
        SOURCES,
        {
            "provider": provider,
            "locator": locator,
            "label": f"{provider} cycle source",
            "token": token,
            "share_with_workspace": True,
        },
    )
    assert created.status_code == 201, created.content
    body = created.json()
    assert body["last_status"] == "never"
    assert token not in created.content.decode()
    return body["id"]


def _sync(client: Client, connection_id: str, token: str) -> dict:
    response = _post(client, f"{SOURCES}{connection_id}/sync/", {})
    assert response.status_code == 200, response.content
    assert token not in response.content.decode()
    return response.json()


def _night_task(payload: dict) -> dict:
    """Call the real Celery task entry the registered family's payload names."""

    from organization_knowledge.consolidation import run_consolidation_for_organization

    return run_consolidation_for_organization.run(*payload["args"], **payload["kwargs"])


def _report(organization: Organization, night: date = NIGHT) -> dict:
    clear_current_organization()
    return nightly_report(dreaming_context(organization_id=organization.id, night=night), night=night)


# ---------------------------------------------------------------------------
# the cycle
# ---------------------------------------------------------------------------


def test_connected_cycle_from_provider_transport_to_the_nights_report(world, provider_transports, caplog):
    caplog.set_level("DEBUG", logger="connected_sources")
    home: Organization = world["home"]
    foreign: Organization = world["foreign"]
    admin = _admin_client(world["admin"])

    primary = _create_source(admin, "slack", SLACK_CHANNEL, SLACK_TOKEN)
    secondary = _create_source(admin, "hubspot", HUBSPOT_PIPELINE, HUBSPOT_TOKEN)

    first = _sync(admin, primary, SLACK_TOKEN)
    assert first["last_status"] == "succeeded", first
    assert first["last_count"] == 1, first
    slack_slug = _proposed_slug(admin, "slack")

    second = _sync(admin, secondary, HUBSPOT_TOKEN)
    assert second["last_status"] == "succeeded", second
    assert second["last_count"] == 1, second
    hubspot_slug = _proposed_slug(admin, "hubspot")

    assert slack_slug != hubspot_slug

    # The provider was actually asked, once per source.
    assert provider_transports["used"] == ["slack", "hubspot"]

    # A repeated sync of unchanged content proposes nothing.
    assert _sync(admin, primary, SLACK_TOKEN)["last_count"] == 0
    assert _sync(admin, secondary, HUBSPOT_TOKEN)["last_count"] == 0

    # The reviewer previews and accepts through the real review API.
    _accept(admin, slack_slug)
    _accept(admin, hubspot_slug)

    # The source-specific provenance is on the accepted record: the provider's
    # external id in the claim and the canonical URL in the body.
    member = _sign_in(world["member"].get_username(), PASSWORD)
    pages = {}
    for slug in (slack_slug, hubspot_slug):
        read = member.get(f"{BRAIN}pages/{slug}/")
        assert read.status_code == 200, read.content
        pages[slug] = read.json()

    slack_refs = {claim["source_ref"] for claim in pages[slack_slug]["claims"]}
    hubspot_refs = {claim["source_ref"] for claim in pages[hubspot_slug]["claims"]}
    # The reference names the connection, then the provider, then the provider's
    # own id: two connections of one provider are never the same object.
    assert any(
        ref.startswith("connected-source:") and ":slack:" in ref for ref in slack_refs
    ), slack_refs
    assert any(
        ref.startswith("connected-source:") and ":hubspot:" in ref for ref in hubspot_refs
    ), hubspot_refs
    # Two sources, two connections: no reference can name both.
    assert slack_refs.isdisjoint(hubspot_refs)
    assert pages[slack_slug]["title"].startswith(SLACK_TITLE)
    assert pages[hubspot_slug]["title"] == HUBSPOT_TITLE
    assert "https://northwind.slack.com/archives/" in pages[slack_slug]["body"]
    assert "Source: https://api.hubapi.com/crm/v3/objects/0-3/987" in pages[hubspot_slug]["body"]
    assert "External id: 987" in pages[hubspot_slug]["body"]

    provenance = member.get(
        PROVENANCE, {"page_key": f"brain:{pages[slack_slug]['id']}"}
    )
    assert provenance.status_code == 200, provenance.content
    assert f"{SLACK_CHANNEL}:1764892800.000100" in provenance.json()["source"]
    hubspot_provenance = member.get(
        PROVENANCE, {"page_key": f"brain:{pages[hubspot_slug]['id']}"}
    )
    assert ":hubspot:987" in hubspot_provenance.json()["source"]

    # Nightly review is turned on in HTTP, and the response states the real cadence.
    enabled = _patch(admin, SETTINGS, {"enabled": True})
    assert enabled.status_code == 200, enabled.content
    assert enabled.json() == {"enabled": True, "utc_hour": 2}
    assert admin.get(SETTINGS).json()["enabled"] is True
    home.refresh_from_db()

    # Let the registered family build its payload at its controlled due time.
    with _patched_now(DUE_AT):
        holders = list(due_rows_for_family(DREAMING_SCHEDULE_FAMILY)(home, "default"))
    assert len(holders) == 1
    admission = holders[0]
    assert admission.task_name == CONSOLIDATION_TASK_NAME
    assert admission.payload["kwargs"]["job"] == "dreaming"
    assert admission.payload["kwargs"]["organization_id"] == str(home.id)
    assert admission.payload["kwargs"]["as_of"] == f"{NIGHT.isoformat()}T00:00:00+00:00"

    # The real task entry runs the night.
    set_current_organization_id(str(home.id))
    try:
        result = _night_task(admission.payload)
    finally:
        clear_current_organization()

    assert result["status"] == "completed", result
    # No model: the optional phrasing provider refused and the night still finished.
    assert result["tending"]["phrasing"]["status"] == "unavailable"
    assert result["tending"]["model_turns"] == 0

    # A non-empty cross-source relationship, naming exactly these two records.
    link_changes = [c for c in result["tending"]["changes"] if c["kind"] == "link"]
    assert {(c["page_slug"], tuple(c["related_slugs"])) for c in link_changes} == {
        (slack_slug, (hubspot_slug,)),
        (hubspot_slug, (slack_slug,)),
    }, link_changes

    unlinked = [
        observation
        for observation in result["observations"]
        if observation["observation_type"] == "unlinked_accepted_pages"
    ]
    assert len(unlinked) == 1
    assert set(unlinked[0]["source_read_ids"]) == {
        f"brain_page_unlinked:{slack_slug}",
        f"brain_page_unlinked:{hubspot_slug}",
    }

    # The persisted report says the same thing, after the ambient tenant is gone.
    report = _report(home)
    assert report["status"] == "completed"
    relation_pages = {
        frozenset(page["slug"] for page in change["pages"])
        for change in report["changes"]
        if change["kind"] == "link"
    }
    assert relation_pages == {frozenset({slack_slug, hubspot_slug})}, report["changes"]
    report_titles = {
        page["title"] for change in report["changes"] for page in change["pages"]
    }
    assert report_titles == {
        pages[slack_slug]["title"],
        pages[hubspot_slug]["title"],
    }
    assert [item["observation_type"] for item in report["observations"]] == [
        "unlinked_accepted_pages"
    ]
    assert report["proposals"], "the night records its proposal"
    assert all(item["status"] == BrainPage.Status.PROPOSED for item in report["proposals"])

    set_current_organization_id(str(home.id))
    try:
        latest = latest_nightly_report(
            KnowledgeRequestContext.from_system_principal(
                organization=str(home.id),
                actor_id="system:connected-cycle-report",
                permission_scope=(READ_PERMISSION,),
                purpose="Read the most recent nightly report.",
                request_id=f"connected-cycle-report:{uuid.uuid4()}",
                system_actor_reason="test readback of the recorded night",
            ),
            as_of=datetime(2026, 12, 5, 12, 0, tzinfo=dt_timezone.utc),
        )
    finally:
        clear_current_organization()
    assert latest["night"] == NIGHT.isoformat()
    assert latest["status"] == "completed"

    # Nothing the night proposed is accepted knowledge yet.
    from context_profiles.tenant_scope import bound_organization_leg

    with bound_organization_leg(home):
        proposed_page = BrainPage.all_objects.get(
            organization_id=home.id, slug=report["proposals"][0]["slug"]
        )
        assert proposed_page.status == BrainPage.Status.PROPOSED
        assert {
            claim.status
            for claim in BrainClaim.all_objects.filter(
                organization_id=home.id, page=proposed_page
            )
        } == {BrainClaim.Status.PROPOSED}
        assert (
            BrainReviewDecision.all_objects.filter(
                organization_id=home.id, page=proposed_page
            ).count()
            == 0
        )

    with bound_organization_leg(home):
        claims_after_first_run = BrainClaim.all_objects.filter(
            organization_id=home.id
        ).count()
        pages_after_first_run = BrainPage.all_objects.filter(
            organization_id=home.id
        ).count()

    # The same night replayed returns its stored receipt and adds nothing.
    set_current_organization_id(str(home.id))
    try:
        replay = _night_task(admission.payload)
    finally:
        clear_current_organization()
    assert replay["receipt"]["receipt_id"] == result["receipt"]["receipt_id"]
    assert replay["tending"]["changes"] == result["tending"]["changes"]
    # A replay returns what the night recorded, with this call's own effects at zero.
    assert replay["replayed"] is True
    assert replay["claims_added"] == 0
    assert replay["proposals_created"] == 0
    with bound_organization_leg(home):
        assert (
            BrainClaim.all_objects.filter(organization_id=home.id).count()
            == claims_after_first_run
        )
        assert (
            BrainPage.all_objects.filter(organization_id=home.id).count()
            == pages_after_first_run
        )

    # A foreign workspace sees no source, no proposal and no page.
    outsider = _admin_client(world["outsider"])
    assert outsider.get(SOURCES).json()["connections"] == []
    assert outsider.get(f"{BRAIN}review-queue/").json()["pages"] == []
    assert outsider.get(f"{BRAIN}pages/{slack_slug}/").status_code == 404
    refused = _patch(outsider, f"{SOURCES}{primary}/", {"enabled": False})
    assert refused.status_code in (403, 404)

    # Credentials never reached a response or a log line on the way here.
    logged = "".join(record.getMessage() for record in caplog.records)
    assert SLACK_TOKEN not in logged
    assert HUBSPOT_TOKEN not in logged


def test_connected_source_tables_are_migrated_with_forced_rls():
    tables = {
        "connected_sources_sourceconnection",
        "connected_sources_sourceitemproposal",
    }
    with connection.cursor() as cursor:
        cursor.execute(
            "select relname, relrowsecurity, relforcerowsecurity from pg_class "
            "where relname = any(%s)",
            [sorted(tables)],
        )
        rows = cursor.fetchall()
    assert {row[0] for row in rows} == tables
    assert all(row[1] and row[2] for row in rows), rows


class _patched_now:
    """Replace ``django.utils.timezone.now`` for the controlled due time."""

    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __enter__(self):
        from django.utils import timezone as module

        self._original = module.now
        module.now = lambda: self.moment
        return self

    def __exit__(self, *_exc):
        from django.utils import timezone as module

        module.now = self._original
        return False
