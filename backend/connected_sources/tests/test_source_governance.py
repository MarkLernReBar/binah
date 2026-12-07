"""A pulled item reaches review, gets accepted, and a later edit recommends a change.

This is the end-to-end property the surface exists for, so it uses the real doors
throughout: the source API, the governed review queue, and the accepted page read.
Nothing here writes a ``BrainPage`` or ``BrainClaim`` status directly.
"""

from __future__ import annotations

import pytest

from connected_sources import services
from organization_knowledge import brain_supersede
from organization_knowledge.models import BrainClaim
from organization_knowledge.services import (
    READ_PERMISSION,
    KnowledgeRequestContext,
)

from .conftest import FakeItem, FakePage, json_post, sign_in, tenant

BRAIN = "/api/v1/organization-knowledge/brain/"
SOURCES = "/api/v1/sources/"
V1 = "Delivery windows are confirmed with the receiving team on Tuesdays."
V2 = "Delivery windows are confirmed with the receiving team on Wednesdays."


def _claims(organization, external_id: str) -> list[BrainClaim]:
    """Claims for one item. The reference is CONNECTION-bound, so the item id is
    matched inside it rather than as a fixed provider-only prefix."""

    with tenant(organization.id):
        return list(
            BrainClaim.all_objects.using("default")
            .filter(
                organization_id=organization.id,
                source_ref__startswith="connected-source:",
                source_ref__contains=f":slack:{external_id}:",
            )
            .order_by("created_at")
        )


@pytest.mark.django_db(transaction=True)
def test_accepted_source_material_is_readable_and_a_later_edit_is_recommended(providers, organizations):
    organization, _other = organizations
    admin = sign_in("review-admin", "admin", organization)
    # Two pages: the first sync reads page 1 and leaves the cursor on page 2,
    # which is where the edited version arrives. That is the real shape of a
    # re-delivery after an edit, not a second "first page".
    providers.set_pages(
        "slack",
        [
            FakePage(items=[FakeItem("ts-1", "Delivery windows", text=V1)]),
            FakePage(items=[FakeItem("ts-1", "Delivery windows", text=V2)]),
        ],
    )

    created = json_post(
        admin,
        SOURCES,
        {
            "provider": "slack",
            "locator": "C0GOV123",
            "label": "Operations channel",
            # A public channel id, and an explicit consent to review its material.
            "token": "xoxb-governance-token",
            "share_with_workspace": True,
        },
    )
    assert created.status_code == 201, created.content
    source_id = created.json()["id"]

    synced = json_post(admin, f"{SOURCES}{source_id}/sync/", {})
    assert synced.status_code == 200, synced.content
    # One interactive page per press, and this simulated provider holds a second
    # page, so the honest status is "partial" with a continuation to press for.
    assert synced.json()["last_status"] == "partial"
    assert synced.json()["last_count"] == 1

    # The proposal is visible to an administrator and carries its provenance.
    queue = admin.get(BRAIN + "review-queue/").json()
    row = next(entry for entry in queue["pages"] if entry["slug"] == "delivery-windows")
    page_id = row["page_id"]
    detail = admin.get(BRAIN + f"pages/delivery-windows/")
    assert detail.status_code == 404  # not readable until accepted

    preview = admin.get(BRAIN + "review-queue/preview/", {"page_id": page_id}).json()
    decision = json_post(
        admin,
        BRAIN + "review-queue/decision/",
        {
            "page_id": page_id,
            "decision": "accept",
            "preview_token": preview["preview_token"],
            "base_version": preview["base"]["version"],
        },
    )
    assert decision.status_code == 200, decision.content

    accepted_page = admin.get(BRAIN + "pages/delivery-windows/")
    assert accepted_page.status_code == 200
    body = accepted_page.json()["body"]
    assert V1 in body
    # Provenance travels with the material: the canonical URL and the stable id.
    assert "Source: https://example.test/item" in body
    assert "External id: ts-1" in body

    accepted = [claim for claim in _claims(organization, "ts-1") if claim.status == "accepted"]
    assert len(accepted) == 1
    accepted_claim_id = accepted[0].id

    # The source changed: a new version must be proposed, and it must recommend
    # replacing the accepted one rather than silently disagreeing with it.
    resynced = json_post(admin, f"{SOURCES}{source_id}/sync/", {})
    assert resynced.status_code == 200, resynced.content
    assert resynced.json()["last_count"] == 1

    claims = _claims(organization, "ts-1")
    proposed = [claim for claim in claims if claim.status == "proposed"]
    assert len(proposed) == 1
    assert str(proposed[0].supersedes_claim_id) == str(accepted_claim_id)
    assert V2 in proposed[0].text

    # The accepted page still serves the old text until an administrator decides
    # on the retirement; a source sync never edits accepted knowledge.
    still_accepted = admin.get(BRAIN + "pages/delivery-windows/")
    assert still_accepted.status_code == 200
    assert V1 in still_accepted.json()["body"]

    context = KnowledgeRequestContext.from_system_principal(
        organization=str(organization.id),
        actor_id="system:governance-test",
        permission_scope=(READ_PERMISSION,),
        purpose="Read pending retirements.",
        request_id="governance-test",
        system_actor_reason="test",
    )
    with tenant(organization.id):
        pending = brain_supersede.pending_retirements(context)
    assert [entry["claim_id"] for entry in pending] == [str(accepted_claim_id)]


@pytest.mark.django_db(transaction=True)
def test_unchanged_content_does_not_repropose_after_acceptance(providers, organizations):
    organization, _other = organizations
    admin = sign_in("repeat-admin", "admin", organization)
    # The same page is re-delivered on the second pull: unchanged content must not
    # propose (and must not spend) again, even after acceptance.
    providers.set_pages(
        "slack",
        [
            FakePage(items=[FakeItem("ts-2", "Weekly sync", text=V1)]),
            FakePage(items=[FakeItem("ts-2", "Weekly sync", text=V1)]),
        ],
    )
    source_id = json_post(
        admin,
        SOURCES,
        {
            "provider": "slack",
            "locator": "C0GOV456",
            "token": "t",
            "share_with_workspace": True,
        },
    ).json()["id"]
    json_post(admin, f"{SOURCES}{source_id}/sync/", {})
    queue = admin.get(BRAIN + "review-queue/").json()
    page_id = next(row["page_id"] for row in queue["pages"] if row["slug"] == "weekly-sync")
    preview = admin.get(BRAIN + "review-queue/preview/", {"page_id": page_id}).json()
    json_post(
        admin,
        BRAIN + "review-queue/decision/",
        {
            "page_id": page_id,
            "decision": "accept",
            "preview_token": preview["preview_token"],
            "base_version": preview["base"]["version"],
        },
    )

    again = json_post(admin, f"{SOURCES}{source_id}/sync/", {})
    assert again.json()["last_count"] == 0
    # The re-delivered page is recognised by hash: no new proposal, no new spend.
    assert again.json()["last_status"] in {"succeeded", "partial"}
    assert len(_claims(organization, "ts-2")) == 1
