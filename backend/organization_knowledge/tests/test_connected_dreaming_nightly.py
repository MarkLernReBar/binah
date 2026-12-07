"""The nightly dreaming run from its scheduled entry point, with approved imported context.

Real HTTP import and review, the real registered schedule family, the real nightly leaf
(``run_consolidation_for_organization`` with ``job="dreaming"``), and the real stored
receipt. No model is configured anywhere in this module: a night that needs one must still
finish, record why the phrasing step did not run, and write nothing it did not source.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

import pytest
from rest_framework.test import APIClient

from organization_knowledge.consolidation import (
    CONSOLIDATION_TASK_NAME,
    DREAMING_JOB,
    FLAG,
    run_consolidation_for_organization,
)
from organization_knowledge.dreaming import dreaming_context, nightly_report
from organization_knowledge.models import BrainClaim, BrainPage, BrainReviewDecision
from organization_knowledge.tests.import_fixture import accepted_source, source_backed_piece
from organization_knowledge.schedule_families import (
    DREAMING_CADENCE,
    DREAMING_FAMILY_KEY,
    DREAMING_SCHEDULE_FAMILY,
    DREAMING_UTC_HOUR,
    _consolidation_build_request_hash,
    _dreaming_build_payload,
    _dreaming_build_request_hash,
    _dreaming_candidate_rows,
)
from task_outbox.envelope import is_migrated_task, is_segmented_migrated_task
from task_outbox.schedule_registry import iter_schedule_families
from tenancy.context import clear_current_organization, set_current_organization_id
from users.models import Membership, Organization, User, UserProfile

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.override_settings(TENANT_RLS_ENABLED=True),
]

BASE = "/api/v1/organization-knowledge/brain/"
SETTINGS = f"{BASE}dreaming/settings/"
NIGHT = "2026-12-05"
LATER_NIGHT = "2026-12-06"


def _user(org, role, label):
    sfx = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        username=f"{label}-{sfx}", email=f"{label}-{sfx}@example.com", password="x-pass-12345"
    )
    UserProfile.objects.create(user=user, organization=org, role=role)
    Membership.objects.create(organization=org, user=user, role=role, is_active=True)
    return user


def _session(client, user, org):
    client.force_login(user)
    session = client.session
    session["org_id"] = str(org.pk)
    session.save()
    set_current_organization_id(str(org.id))
    return client


def _client(user, org):
    return _session(APIClient(), user, org)


def _accept(client, slug):
    queue = client.get(f"{BASE}review-queue/").json()
    page_id = next(page["page_id"] for page in queue["pages"] if page["slug"] == slug)
    preview = client.get(f"{BASE}review-queue/preview/", {"page_id": page_id})
    assert preview.status_code == 200, preview.content
    binding = preview.json()
    response = client.post(
        f"{BASE}review-queue/decision/",
        {
            "decision": "accept",
            "page_id": page_id,
            "preview_token": binding["preview_token"],
            "base_version": binding["base"]["version"],
        },
        format="json",
    )
    assert response.status_code == 200, response.content
    return page_id


def _import_and_accept(client, *, signal_kind, source_ref, title, statement, subkind):
    response = client.post(
        f"{BASE}knowledge/",
        {
            "signal_kind": signal_kind,
            "source_ref": source_ref,
            "title": title,
            "statement": statement,
            "subkind": subkind,
            "observed_at": "2026-12-01",
        },
        format="json",
    )
    assert response.status_code == 201, response.content
    slug = response.json()["slug"]
    _accept(client, slug)
    return slug


def _run_night(org, night=NIGHT):
    """The scheduled leaf, called with the payload kwargs the family builds."""

    set_current_organization_id(str(org.id))
    try:
        return run_consolidation_for_organization.run(
            organization_id=str(org.id),
            as_of=f"{night}T00:00:00+00:00",
            job=DREAMING_JOB,
        )
    finally:
        clear_current_organization()


def _report(org, night=NIGHT):
    """The stored night, read back with NO ambient tenant context.

    The report is what a person sees in "What changed overnight"; it must read the night it
    recorded from the receipt and the rows, not from whatever happens to be bound in the
    process that asks.
    """

    clear_current_organization()
    day = date.fromisoformat(night)
    return nightly_report(dreaming_context(organization_id=org.id, night=day), night=day)


def _imported_piece(org, *, slug, title, claim_text, source_ref, observed_at):
    """One approved imported piece in the shape the accepted-knowledge backfill writes.

    The piece is mirrored as a read-only page (``source_projection_id`` set) backed by a
    real accepted projection, so the product's own source gate decides whether a reader
    may reach it: current revision, eligible, no access grant required. The claim carries
    the outside source it was imported from (``<provider>:<ref>``).
    """

    provider, _separator, reference = source_ref.partition(":")
    source = accepted_source(
        org,
        provider=provider,
        source_ref=reference,
        name=title,
        text=claim_text,
        observed_at=observed_at,
    )
    return source_backed_piece(
        org,
        slug=slug,
        title=title,
        claim_text=claim_text,
        source=source,
        observed_at=observed_at,
    )


def _at(day, hour=0, minute=0):
    return datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:00+00:00")


@pytest.fixture
def world():
    a = Organization.objects.create(
        name="Night A", slug=f"night-a-{uuid.uuid4().hex[:8]}", settings={"other_key": "kept"}
    )
    b = Organization.objects.create(name="Night B", slug=f"night-b-{uuid.uuid4().hex[:8]}")
    yield {
        "a": a,
        "b": b,
        "admin": _user(a, "admin", "admin"),
        "member": _user(a, "user", "member"),
        "admin_b": _user(b, "admin", "admin-b"),
    }
    clear_current_organization()


def test_an_admin_reads_and_writes_the_one_nightly_setting(world):
    assert DREAMING_UTC_HOUR == 2
    client = _client(world["admin"], world["a"])
    read = client.get(SETTINGS)
    assert read.status_code == 200, read.content
    assert read.json() == {"enabled": False, "utc_hour": 2}

    written = client.patch(SETTINGS, {"enabled": True}, format="json")
    assert written.status_code == 200, written.content
    assert written.json() == {"enabled": True, "utc_hour": 2}
    world["a"].refresh_from_db()
    assert world["a"].settings[FLAG] is True
    assert world["a"].settings["other_key"] == "kept"

    assert client.get(SETTINGS).json()["enabled"] is True
    assert client.patch(SETTINGS, {"enabled": False}, format="json").json()["enabled"] is False
    world["a"].refresh_from_db()
    assert world["a"].settings[FLAG] is False


def test_only_an_admin_may_read_or_write_it(world):
    client = _client(world["member"], world["a"])
    for response in (
        client.get(SETTINGS),
        client.patch(SETTINGS, {"enabled": True}, format="json"),
    ):
        assert response.status_code == 403
        assert "administrator" in response.json()["detail"].lower()
    world["a"].refresh_from_db()
    assert FLAG not in world["a"].settings


def test_the_body_must_be_an_explicit_boolean(world):
    client = _client(world["admin"], world["a"])
    for body in ({"enabled": "true"}, {}, {"enabled": 1}, {"enabled": True, "extra": 1}):
        response = client.patch(SETTINGS, body, format="json")
        assert response.status_code == 400, (body, response.content)
    world["a"].refresh_from_db()
    assert FLAG not in world["a"].settings


def test_a_session_write_without_a_csrf_token_is_refused(world):
    strict = _session(APIClient(enforce_csrf_checks=True), world["admin"], world["a"])
    assert strict.get(SETTINGS).status_code == 200
    assert strict.patch(SETTINGS, {"enabled": True}, format="json").status_code == 403
    world["a"].refresh_from_db()
    assert FLAG not in world["a"].settings


def test_the_switch_admits_the_registered_family_once_a_night_at_its_own_clock(world):
    registered = {family.family_key: family for family in iter_schedule_families()}
    assert DREAMING_FAMILY_KEY in registered
    assert registered[DREAMING_FAMILY_KEY] == DREAMING_SCHEDULE_FAMILY
    assert is_migrated_task(CONSOLIDATION_TASK_NAME)
    assert is_segmented_migrated_task(CONSOLIDATION_TASK_NAME)

    # The cadence is the explicit clock: nothing before 02:00 UTC, and every later tick
    # that day collapses onto the same day-keyed admission (so an outage at 02:00 still
    # runs that night, and a second tick does not run it twice).
    assert DREAMING_CADENCE.is_due(_at("2026-12-05", 1, 59)) is False
    assert DREAMING_CADENCE.is_due(_at("2026-12-05", 2, 0)) is True
    assert DREAMING_CADENCE.is_due(_at("2026-12-05", 23, 0)) is True
    assert DREAMING_CADENCE.period_key(_at("2026-12-05", 2, 0)) == DREAMING_CADENCE.period_key(
        _at("2026-12-05", 23, 0)
    )

    # Off by default: a workspace that never decided runs nothing.
    assert list(_dreaming_candidate_rows(world["a"], "default")) == []

    client = _client(world["admin"], world["a"])
    assert client.patch(SETTINGS, {"enabled": True}, format="json").status_code == 200
    world["a"].refresh_from_db()
    candidates = list(_dreaming_candidate_rows(world["a"], "default"))
    assert len(candidates) == 1

    payload = _dreaming_build_payload(world["a"], candidates[0])
    assert payload["kwargs"]["job"] == "dreaming"
    assert payload["kwargs"]["organization_id"] == str(world["a"].id)
    assert payload["kwargs"]["as_of"] == f"{NIGHT}T00:00:00+00:00"
    # Both nightly jobs share one task name, so their request hashes must not collide on
    # the same organization and night, or one night would replay the other's receipt.
    assert _dreaming_build_request_hash(world["a"], candidates[0]) != (
        _consolidation_build_request_hash(world["a"], candidates[0])
    )


def test_two_approved_imports_make_a_sourced_relationship_without_a_model(world):
    client = _client(world["admin"], world["a"])
    first = _import_and_accept(
        client,
        signal_kind="slack_thread",
        source_ref="slack:C0NIGHT:1700000000.000100",
        title="Northwind pricing objection in the deal thread",
        statement="Northwind procurement pushed back on per-seat analytics pricing.",
        subkind="objection_raised",
    )
    second = _import_and_accept(
        client,
        signal_kind="crm_outcome",
        source_ref="hubspot:deal-4242",
        title="Northwind analytics deal closed lost on pricing",
        statement="The Northwind analytics deal was lost after a pricing objection.",
        subkind="closed_lost",
    )

    assert client.patch(SETTINGS, {"enabled": True}, format="json").status_code == 200
    result = _run_night(world["a"])
    assert result["status"] == "completed", result
    # No model is configured: the night still finishes, says so, and spends no turn.
    assert result["tending"]["phrasing"]["status"] == "unavailable"
    assert result["tending"]["model_turns"] == 0

    unlinked = [
        observation
        for observation in result["observations"]
        if observation["observation_type"] == "unlinked_accepted_pages"
    ]
    assert len(unlinked) == 1
    assert set(unlinked[0]["source_read_ids"]) == {
        f"brain_page_unlinked:{first}",
        f"brain_page_unlinked:{second}",
    }
    links = [change for change in result["tending"]["changes"] if change["kind"] == "link"]
    assert {change["page_slug"] for change in links} == {first, second}

    report = _report(world["a"])
    assert report["status"] == "completed"
    assert [observation["observation_type"] for observation in report["observations"]] == [
        "unlinked_accepted_pages"
    ]
    assert report["changes"], "the relationship proposal is visible in the night's report"
    assert report["proposals"][0]["slug"] == unlinked[0]["slug"]
    assert report["proposals"][0]["status"] == BrainPage.Status.PROPOSED

    replay = _run_night(world["a"])
    assert replay["receipt"]["receipt_id"] == result["receipt"]["receipt_id"]
    assert replay["claims_added"] == 0
    assert replay["proposals_created"] == 0


def test_two_approved_imported_pieces_about_one_subject_become_one_sourced_insight(world):
    _imported_piece(
        world["a"],
        slug="objection-northwind-pricing-per-seat",
        title="Northwind pricing objection",
        claim_text="Northwind objected to per-seat analytics pricing.",
        source_ref="slack:C0NIGHT:1700000000.000100",
        observed_at=_at("2026-12-01"),
    )
    _imported_piece(
        world["a"],
        slug="objection-northwind-pricing-site-budget",
        title="Northwind pricing objection from procurement",
        claim_text="Northwind procurement said per-seat analytics pricing did not fit.",
        source_ref="hubspot:deal-4242",
        observed_at=_at("2026-12-02"),
    )

    client = _client(world["admin"], world["a"])
    assert client.patch(SETTINGS, {"enabled": True}, format="json").status_code == 200
    result = _run_night(world["a"])
    assert result["status"] == "completed", result
    observations = [
        observation
        for observation in result["observations"]
        if observation["observation_type"] == "imported_source_relationship"
    ]
    assert len(observations) == 1, result["observations"]
    observation = observations[0]
    assert observation["surface"] == "brain_imports"
    assert observation["status"] == "stated"
    assert observation["action"] == "created"
    assert set(observation["source_read_ids"]) == {
        "brain_imported_piece:objection-northwind-pricing-per-seat",
        "brain_imported_piece:objection-northwind-pricing-site-budget",
    }

    # The insight is a proposal: it names both approved pieces and the outside source each
    # came from, and nothing about it is accepted until a person decides.
    proposal = BrainPage.all_objects.get(
        organization=world["a"], slug=observation["slug"]
    )
    assert proposal.status == BrainPage.Status.PROPOSED
    claims = list(
        BrainClaim.all_objects.filter(organization=world["a"], page=proposal).order_by("id")
    )
    assert {claim.status for claim in claims} == {BrainClaim.Status.PROPOSED}
    texts = " ".join(claim.text for claim in claims)
    assert "Northwind pricing objection" in texts
    assert "slack:C0NIGHT:1700000000.000100" in texts
    assert "hubspot:deal-4242" in texts
    assert BrainReviewDecision.all_objects.filter(organization=world["a"]).count() == 0
    assert (
        BrainPage.all_objects.filter(
            organization=world["a"], status=BrainPage.Status.ACCEPTED
        ).count()
        == 2
    )

    # Durable readback: the stored night is readable with no tenant context bound.
    report = _report(world["a"])
    assert report["status"] == "completed"
    assert [item["observation_type"] for item in report["observations"]] == [
        "imported_source_relationship"
    ]
    assert [item["slug"] for item in report["proposals"]] == [observation["slug"]]
    assert report["proposals"][0]["claims"]

    replay = _run_night(world["a"])
    assert replay["receipt"]["receipt_id"] == result["receipt"]["receipt_id"]
    assert replay["claims_added"] == 0
    assert (
        BrainClaim.all_objects.filter(organization=world["a"], page=proposal).count()
        == len(claims)
    )


def test_a_dismissed_insight_is_not_proposed_again_and_another_workspace_is_untouched(world):
    _imported_piece(
        world["a"],
        slug="objection-northwind-pricing-per-seat",
        title="Northwind pricing objection",
        claim_text="Northwind objected to per-seat analytics pricing.",
        source_ref="slack:C0NIGHT:1700000000.000100",
        observed_at=_at("2026-12-01"),
    )
    _imported_piece(
        world["a"],
        slug="objection-northwind-pricing-site-budget",
        title="Northwind pricing objection from procurement",
        claim_text="Northwind procurement said per-seat analytics pricing did not fit.",
        source_ref="hubspot:deal-4242",
        observed_at=_at("2026-12-02"),
    )
    _imported_piece(
        world["b"],
        slug="objection-contoso-pricing-per-seat",
        title="Contoso pricing objection",
        claim_text="Contoso objected to per-seat analytics pricing.",
        source_ref="slack:C0OTHER:1700000000.000200",
        observed_at=_at("2026-12-01"),
    )
    _imported_piece(
        world["b"],
        slug="objection-contoso-pricing-site-budget",
        title="Contoso pricing objection from procurement",
        claim_text="Contoso procurement said per-seat analytics pricing did not fit.",
        source_ref="hubspot:deal-9090",
        observed_at=_at("2026-12-02"),
    )

    client = _client(world["admin"], world["a"])
    assert client.patch(SETTINGS, {"enabled": True}, format="json").status_code == 200
    assert _client(world["admin_b"], world["b"]).patch(
        SETTINGS, {"enabled": True}, format="json"
    ).status_code == 200

    first = _run_night(world["a"])
    observation = next(
        item
        for item in first["observations"]
        if item["observation_type"] == "imported_source_relationship"
    )
    assert all("contoso" not in read_id for read_id in observation["source_read_ids"])
    assert _report(world["b"])["status"] == "not_run"
    # The workspace total after the first night: the two approved pieces' own source
    # claims plus what that night cited. A later night must not move it.
    claims_after_first = BrainClaim.all_objects.filter(organization=world["a"]).count()
    assert claims_after_first == first["claims_added"] + 2

    client = _client(world["admin"], world["a"])
    queue = client.get(f"{BASE}review-queue/").json()
    page_id = next(page["page_id"] for page in queue["pages"] if page["slug"] == observation["slug"])
    dismissed = client.post(
        f"{BASE}review-queue/decision/",
        {"decision": "dismiss", "page_id": page_id, "reason": "Not a relationship we use"},
        format="json",
    )
    assert dismissed.status_code == 200, dismissed.content

    second = _run_night(world["a"], LATER_NIGHT)
    again = next(
        item
        for item in second["observations"]
        if item["observation_type"] == "imported_source_relationship"
    )
    assert again["action"] == "skipped_dismissed"
    assert again["claims_added"] == 0
    assert (
        BrainClaim.all_objects.filter(organization=world["a"]).count() == claims_after_first
    )

    other = _run_night(world["b"], LATER_NIGHT)
    other_observation = next(
        item
        for item in other["observations"]
        if item["observation_type"] == "imported_source_relationship"
    )
    assert set(other_observation["source_read_ids"]) == {
        "brain_imported_piece:objection-contoso-pricing-per-seat",
        "brain_imported_piece:objection-contoso-pricing-site-budget",
    }
    assert all("northwind" not in read_id for read_id in other_observation["source_read_ids"])
    for organization in (world["a"], world["b"]):
        assert BrainPage.all_objects.filter(
            organization=organization, slug=other_observation["slug"]
        ).exists()
