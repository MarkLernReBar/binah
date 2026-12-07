"""Company Brain over HTTP: review queue, decisions, accepted reads, history, restore.

Real DRF views through URL routing, real permission classes, real RLS.
"""

from __future__ import annotations

import uuid

import pytest
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient

from organization_knowledge import brain_review
from organization_knowledge.models import BrainPageRevision, BrainReviewDecision
from organization_knowledge.services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeRequestContext,
)
from tenancy.context import clear_current_organization, set_current_organization_id
from users.models import Membership, Organization, User, UserProfile

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.override_settings(TENANT_RLS_ENABLED=True),
]

BASE = "/api/v1/organization-knowledge/brain/"


def _user(org, role, label):
    sfx = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        username=f"{label}-{sfx}", email=f"{label}-{sfx}@example.com", password="x-pass-12345"
    )
    UserProfile.objects.create(user=user, organization=org, role=role)
    # Unlinked twin of the profile role. The current resolver reads the mirror
    # only while no linked Membership exists; the flip resolver reads this row.
    Membership.objects.create(
        organization=org,
        user=user,
        role=role,
        is_active=True,
    )
    return user


def _client(user, org):
    set_current_organization_id(str(org.id))
    client = APIClient()
    client.force_login(user)
    session = client.session
    session["org_id"] = str(org.pk)
    session.save()
    return client


@pytest.fixture
def world():
    a = Organization.objects.create(name="Brain A", slug=f"brain-a-{uuid.uuid4().hex[:8]}")
    b = Organization.objects.create(name="Brain B", slug=f"brain-b-{uuid.uuid4().hex[:8]}")
    w = {
        "a": a,
        "b": b,
        "admin": _user(a, "admin", "admin"),
        "member": _user(a, "user", "member"),
        "viewer": _user(a, "viewer", "viewer"),
        "admin_b": _user(b, "admin", "admin-b"),
    }
    yield w
    clear_current_organization()


def _propose(org, slug, claims=()):
    set_current_organization_id(str(org.id))
    ctx = KnowledgeRequestContext._build(
        organization=org,
        actor_id="aria:writer",
        permission_scope=(WRITE_PERMISSION, READ_PERMISSION),
        purpose="Propose a Brain page for the HTTP tests.",
        request_id=f"brain-http:{uuid.uuid4()}",
    )
    brain_review.propose_page(
        ctx,
        page_type="concept",
        title=f"Title {slug}",
        slug=slug,
        body="body text",
        as_of=timezone.now(),
        claims=claims,
    )


def _queue(client):
    resp = client.get(f"{BASE}review-queue/")
    assert resp.status_code == 200, resp.content
    return resp.json()


def _page_id(client, slug):
    return next(p["page_id"] for p in _queue(client)["pages"] if p["slug"] == slug)


def _decide(client, **body):
    return client.post(f"{BASE}review-queue/decision/", body, format="json")


def _preview_binding(client, **selection):
    query = {
        key: str(value).lower() if isinstance(value, bool) else value
        for key, value in selection.items()
    }
    response = client.get(f"{BASE}review-queue/preview/", query)
    assert response.status_code == 200, response.content
    preview = response.json()
    return {"preview_token": preview["preview_token"], "base_version": preview["base"]["version"]}


def _preview_then_accept(client, *, decision="accept", **selection):
    assert decision == "accept"
    binding = _preview_binding(client, **selection)
    return _decide(client, decision="accept", **selection, **binding)


def test_review_queue_has_an_http_endpoint(world):
    match = resolve(f"/api/v1/organization-knowledge/brain/review-queue/")
    assert match.func.cls.__name__ == "BrainReviewQueueView"
    _propose(world["a"], "alpha")
    queue = _queue(_client(world["admin"], world["a"]))
    assert [p["slug"] for p in queue["pages"]] == ["alpha"]
    assert queue["claims"] == [] and queue["edits"] == []


@pytest.mark.parametrize("who", ["member", "viewer"])
def test_queue_and_decision_refuse_non_admins_with_a_plain_message(world, who):
    _propose(world["a"], "alpha")
    admin_page = _page_id(_client(world["admin"], world["a"]), "alpha")
    client = _client(world[who], world["a"])
    for resp in (
        client.get(f"{BASE}review-queue/"),
        _decide(client, decision="accept", page_id=admin_page),
        _decide(client, decision="dismiss", page_id=admin_page, reason="no"),
    ):
        assert resp.status_code == 403
        assert "administrator" in resp.json()["detail"].lower()
    still = _queue(_client(world["admin"], world["a"]))["pages"]
    assert [p["slug"] for p in still] == ["alpha"]


def test_unauthenticated_is_refused(world):
    assert APIClient().get(f"{BASE}review-queue/").status_code in (401, 403)


def test_admin_accept_writes_revision_decision_and_user_actor(world):
    _propose(world["a"], "alpha")
    client = _client(world["admin"], world["a"])
    resp = _preview_then_accept(client, decision="accept", page_id=_page_id(client, "alpha"))
    assert resp.status_code == 200, resp.content
    assert resp.json()["revision_version"] == 1
    set_current_organization_id(str(world["a"].id))
    revisions = BrainPageRevision.objects.for_organization(world["a"].id)
    decisions = BrainReviewDecision.objects.for_organization(world["a"].id)
    assert revisions.count() == 1 and decisions.count() == 1
    assert revisions.get().accepted_by == f"user:{world['admin'].id}"
    assert decisions.get().actor_id == f"user:{world['admin'].id}"
    assert _queue(client)["pages"] == []


def test_double_accept_is_409(world):
    _propose(world["a"], "alpha")
    client = _client(world["admin"], world["a"])
    page_id = _page_id(client, "alpha")
    binding = _preview_binding(client, page_id=page_id)
    assert _decide(client, decision="accept", page_id=page_id, **binding).status_code == 200
    assert _decide(client, decision="accept", page_id=page_id, **binding).status_code == 409
    assert _decide(client, decision="accept", page_id=page_id).status_code == 409
    assert _decide(client, decision="dismiss", page_id=page_id, reason="late").status_code == 409


def test_dismiss_needs_a_reason_keeps_the_row_and_never_reads(world):
    _propose(world["a"], "alpha")
    client = _client(world["admin"], world["a"])
    page_id = _page_id(client, "alpha")
    assert _decide(client, decision="dismiss", page_id=page_id).status_code == 400
    resp = _decide(client, decision="dismiss", page_id=page_id, reason="Not our wording")
    assert resp.status_code == 200, resp.content
    set_current_organization_id(str(world["a"].id))
    decision = BrainReviewDecision.objects.for_organization(world["a"].id).get()
    assert decision.reason == "Not our wording"
    assert _queue(client)["pages"] == []
    assert client.get(f"{BASE}pages/alpha/").status_code == 404


def test_claim_level_accept_on_an_accepted_page(world):
    _propose(world["a"], "alpha")
    client = _client(world["admin"], world["a"])
    _preview_then_accept(client, decision="accept", page_id=_page_id(client, "alpha"))
    set_current_organization_id(str(world["a"].id))
    ctx = KnowledgeRequestContext._build(
        organization=world["a"],
        actor_id="aria:writer",
        permission_scope=(WRITE_PERMISSION, READ_PERMISSION),
        purpose="Propose a Brain claim for the HTTP tests.",
        request_id=f"brain-http:{uuid.uuid4()}",
    )
    brain_review.propose_claim(
        ctx, slug="alpha", text="Fact", source_ref="doc:1", observed_at=timezone.now()
    )
    queue = _queue(client)
    assert [c["text"] for c in queue["claims"]] == ["Fact"]
    resp = _preview_then_accept(
        client,
        decision="accept",
        page_slug=queue["claims"][0]["page_slug"],
        claim_id=queue["claims"][0]["claim_id"],
    )
    assert resp.status_code == 200, resp.content
    page = client.get(f"{BASE}pages/alpha/").json()
    assert [c["text"] for c in page["claims"]] == ["Fact"]
    assert page["claims"][0]["revision_version"] == 2


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"decision": "maybe", "page_id": str(uuid.uuid4())},
        {"decision": "accept"},
        {"decision": "accept", "page_id": "not-a-uuid"},
        {"decision": "accept", "page_id": str(uuid.uuid4()), "claim_id": "nope"},
    ],
)
def test_malformed_decisions_are_400(world, body):
    resp = _decide(_client(world["admin"], world["a"]), **body)
    assert resp.status_code == 400
    assert resp.json()["detail"]


def test_claim_decision_by_slug_of_an_unaccepted_page_is_404(world):
    _propose(world["a"], "alpha")
    resp = _decide(
        _client(world["admin"], world["a"]),
        decision="accept",
        page_slug="alpha",
        claim_id=str(uuid.uuid4()),
    )
    assert resp.status_code == 404


def test_unknown_proposal_is_404(world):
    resp = _decide(
        _client(world["admin"], world["a"]), decision="accept", page_id=str(uuid.uuid4())
    )
    assert resp.status_code == 404


def test_other_org_cannot_see_or_decide(world):
    _propose(world["a"], "alpha")
    page_id = _page_id(_client(world["admin"], world["a"]), "alpha")
    other = _client(world["admin_b"], world["b"])
    assert _queue(other)["pages"] == []
    assert _decide(other, decision="accept", page_id=page_id).status_code == 404
    assert _decide(other, decision="dismiss", page_id=page_id, reason="x").status_code == 404
    _preview_then_accept(_client(world["admin"], world["a"]), decision="accept", page_id=page_id)
    assert _client(world["admin_b"], world["b"]).get(f"{BASE}pages/alpha/").status_code == 404
    assert other.get(f"{BASE}pages/alpha/history/").status_code == 404


def test_accepted_only_reads_by_members_and_viewers(world):
    _propose(world["a"], "alpha")
    admin = _client(world["admin"], world["a"])
    for who in ("member", "viewer"):
        assert _client(world[who], world["a"]).get(f"{BASE}pages/alpha/").status_code == 404
        assert _client(world[who], world["a"]).get(f"{BASE}pages/alpha/history/").status_code == 404
    _preview_then_accept(admin, decision="accept", page_id=_page_id(admin, "alpha"))
    for who in ("member", "viewer"):
        client = _client(world[who], world["a"])
        page = client.get(f"{BASE}pages/alpha/")
        assert page.status_code == 200 and page.json()["title"] == "Title alpha"
        assert client.get(f"{BASE}pages/alpha/history/").status_code == 200


def test_history_newest_first_and_restore_is_a_new_revision(world):
    _propose(world["a"], "alpha")
    admin = _client(world["admin"], world["a"])
    _preview_then_accept(admin, decision="accept", page_id=_page_id(admin, "alpha"))
    set_current_organization_id(str(world["a"].id))
    ctx = KnowledgeRequestContext._build(
        organization=world["a"],
        actor_id="aria:writer",
        permission_scope=(WRITE_PERMISSION, READ_PERMISSION),
        purpose="Propose a Brain edit for the HTTP tests.",
        request_id=f"brain-http:{uuid.uuid4()}",
    )
    page_id = admin.get(f"{BASE}pages/alpha/").json()["id"]
    set_current_organization_id(str(world["a"].id))
    brain_review.propose_page_edit(
        ctx, slug="alpha", title="Title alpha", body="second body", reason="sharper"
    )
    edit = admin.get(f"{BASE}review-queue/").json()["edits"][0]
    assert (
        _preview_then_accept(
            admin, decision="accept", page_id=page_id, edit_id=edit["edit_id"]
        ).status_code
        == 200
    )
    hist = admin.get(f"{BASE}pages/alpha/history/").json()["revisions"]
    assert [r["version"] for r in hist] == [2, 1]
    assert hist[0]["reason"] == "sharper" and hist[0]["accepted_by"] == f"user:{world['admin'].id}"

    for who in ("member", "viewer"):
        denied = _client(world[who], world["a"]).post(
            f"{BASE}pages/alpha/restore/", {"version": 1}, format="json"
        )
        assert denied.status_code == 403
    assert (
        admin.post(f"{BASE}pages/alpha/restore/", {"version": "x"}, format="json").status_code
        == 400
    )
    assert (
        admin.post(f"{BASE}pages/alpha/restore/", {"version": 9}, format="json").status_code == 404
    )
    ok = admin.post(f"{BASE}pages/alpha/restore/", {"version": 1, "reason": "back"}, format="json")
    assert ok.status_code == 200 and ok.json()["revision_version"] == 3
    hist = admin.get(f"{BASE}pages/alpha/history/").json()["revisions"]
    assert [r["version"] for r in hist] == [3, 2, 1]
    assert admin.get(f"{BASE}pages/alpha/").json()["body"] == "body text"


def test_wiki_catch_all_still_serves_wiki_pages_after_brain_routes():
    assert (
        resolve("/api/v1/organization-knowledge/wiki/pages/x/").func.cls.__name__
        == "KnowledgeWikiPageView"
    )


def test_page_list_is_accepted_only_and_org_scoped(world):
    _propose(world["a"], "alpha")
    _propose(world["a"], "beta")
    admin = _client(world["admin"], world["a"])
    assert admin.get(f"{BASE}pages/").json() == {"pages": []}
    _preview_then_accept(admin, decision="accept", page_id=_page_id(admin, "alpha"))
    listed = _client(world["viewer"], world["a"]).get(f"{BASE}pages/").json()["pages"]
    assert [p["slug"] for p in listed] == ["alpha"]
    assert _client(world["admin_b"], world["b"]).get(f"{BASE}pages/").json() == {"pages": []}


def test_preview_blind_accept_refuses_without_writes(world):
    _propose(world["a"], "blind")
    client = _client(world["admin"], world["a"])
    response = _decide(client, decision="accept", page_id=_page_id(client, "blind"))
    assert response.status_code == 400, response.content
    assert response.json() == {
        "detail": "A complete proposal preview is required before acceptance."
    }
    assert BrainPageRevision.objects.for_organization(world["a"].id).count() == 0
    assert BrainReviewDecision.objects.for_organization(world["a"].id).count() == 0


def test_preview_detail_includes_full_body(world):
    _propose(world["a"], "detail")
    client = _client(world["admin"], world["a"])
    response = client.get(f"{BASE}review-queue/preview/", {"page_id": _page_id(client, "detail")})
    assert response.status_code == 200, response.content
    assert response.json()["proposed"]["body"] == "body text"
    assert response.json()["complete"] is True


@pytest.mark.acceptance
def test_preview_complete_page_claim_and_empty_edit_read_back_exact_bytes(world):
    from datetime import timedelta

    from organization_knowledge.models import BrainClaim, BrainPage

    org = world["a"]
    body = ("Full Unicode Ω — e\u0301\r\n" * 350) + "final line  \n"
    _propose(
        org,
        "full",
        claims=[
            {
                "text": "Full fact",
                "source_ref": "doc:" + "x" * 400,
                "observed_at": timezone.now(),
                "confidence": "high",
            },
            {
                "text": "Other initial fact",
                "source_ref": "doc:initial",
                "observed_at": timezone.now(),
                "confidence": "low",
            },
        ],
    )
    BrainPage.objects.for_organization(org.id).filter(slug="full").update(body=body)
    initial_claims = list(
        BrainClaim.objects.for_organization(org.id).filter(page__slug="full").order_by("id")
    )
    for index, initial in enumerate(initial_claims):
        BrainClaim.objects.for_organization(org.id).filter(id=initial.id).update(
            observed_at=timezone.now() - timedelta(days=index + 1)
        )

    client = _client(world["admin"], org)
    page_id = _page_id(client, "full")
    response = client.get(f"{BASE}review-queue/preview/", {"page_id": page_id})
    assert response.status_code == 200, response.content
    assert response["Cache-Control"] == "private, no-store"
    preview = response.json()
    assert preview["base"] == {"kind": "absent", "version": 0, "revision_id": None, "content": None}
    assert preview["proposed"]["body"] == body
    assert (
        next(c for c in preview["proposed"]["claims"] if c["text"] == "Full fact")["source_ref"]
        == "doc:" + "x" * 400
    )
    assert preview["reason"] is None and preview["deferred_claims"] == []
    assert "body" not in _queue(client)["pages"][0]
    binding = {"preview_token": preview["preview_token"], "base_version": 0}
    receipt = _decide(client, decision="accept", page_id=page_id, **binding)
    assert receipt.status_code == 200
    assert set(receipt.json()["accepted_claims"]) == {
        c["claim_id"] for c in preview["proposed"]["claims"]
    }
    assert receipt.json()["accepted_claims"] == [str(c.id) for c in initial_claims]
    assert receipt.json()["accepted_claims"] != [
        c["claim_id"] for c in preview["proposed"]["claims"]
    ]
    creation = client.get(f"{BASE}pages/full/history/").json()["revisions"][0]
    assert creation["page_type"] == preview["proposed"]["page_type"]
    assert creation["as_of"] == preview["proposed"]["as_of"]
    assert {tuple(p.values()) for p in creation["accepted_proposals"]} == {
        ("page", page_id),
        *(("claim", c["claim_id"]) for c in preview["proposed"]["claims"]),
    }
    assert client.get(f"{BASE}pages/full/").json()["body"] == body
    assert _decide(client, decision="accept", page_id=page_id, **binding).status_code == 409
    ctx = KnowledgeRequestContext._build(
        organization=org,
        actor_id="aria:writer",
        permission_scope=(WRITE_PERMISSION, READ_PERMISSION),
        purpose="Propose exact native changes.",
        request_id="preview-roundtrip",
    )
    set_current_organization_id(str(org.id))
    claim = brain_review.propose_claim(
        ctx, slug="full", text="second", source_ref="doc:2", observed_at=timezone.now()
    )
    selection = {"page_slug": "full", "claim_id": claim["claim_id"]}
    preview = client.get(f"{BASE}review-queue/preview/", selection).json()
    assert preview["base"]["content"]["body"] == preview["proposed"]["body"] == body
    assert {c["text"] for c in preview["proposed"]["claims"]} == {
        "Full fact",
        "Other initial fact",
        "second",
    }
    assert preview["proposer"]["actor_ref"] is None
    assert (
        _decide(
            client,
            decision="accept",
            page_id=page_id,
            claim_id=claim["claim_id"],
            preview_token=preview["preview_token"],
            base_version=1,
        ).status_code
        == 200
    )
    set_current_organization_id(str(org.id))
    edit = brain_review.propose_page_edit(
        ctx, slug="full", title="Empty Ω", body="", reason="Remove obsolete text"
    )
    selection = {"page_id": page_id, "edit_id": edit["edit_id"]}
    preview = client.get(f"{BASE}review-queue/preview/", selection).json()
    assert preview["base"]["content"]["body"] == body and preview["proposed"]["body"] == ""
    assert preview["reason"] == "Remove obsolete text"
    assert preview["proposed"]["claims"] == preview["base"]["content"]["claims"]
    assert preview["diff"]["body_changed"] is True
    assert (
        _decide(
            client,
            decision="accept",
            **selection,
            preview_token=preview["preview_token"],
            base_version=2,
        ).status_code
        == 200
    )
    readback = client.get(f"{BASE}pages/full/").json()
    assert readback["body"] == "" and readback["title"] == "Empty Ω"
    history = client.get(f"{BASE}pages/full/history/").json()["revisions"]
    assert [r["version"] for r in history] == [3, 2, 1]
    assert history[0]["accepted_proposals"] == [{"kind": "edit", "proposal_id": edit["edit_id"]}]
    assert history[1]["accepted_proposals"] == [{"kind": "claim", "proposal_id": claim["claim_id"]}]
    assert history[0]["page_type"] == preview["proposed"]["page_type"]
    assert history[0]["as_of"] == preview["proposed"]["as_of"]
    assert {c["id"]: c["revision_version"] for c in readback["claims"]} == {
        **{c["id"]: 1 for c in creation["claims"]},
        claim["claim_id"]: 2,
    }
    assert [c["id"] for c in history[0]["claims"]] == [
        c["claim_id"] for c in preview["proposed"]["claims"]
    ]

    # Actual HTTP diff records must keep title and final-body additions on separate lines.
    for title, body_text, expected_body_diff in [
        ("New title", "old", "+old\n\\ No newline at end of file\n"),
        (
            "Newer title",
            "new",
            "-old\n\\ No newline at end of file\n+new\n\\ No newline at end of file\n",
        ),
        ("Newer title", "new\n", "-new\n\\ No newline at end of file\n+new\n"),
        ("Newer title", "new\r\n", "-new\n+new\r\n"),
    ]:
        set_current_organization_id(str(org.id))
        edit = brain_review.propose_page_edit(
            ctx, slug="full", title=title, body=body_text, reason="Exact newline diff"
        )
        selection = {"page_id": page_id, "edit_id": edit["edit_id"]}
        detailed = client.get(f"{BASE}review-queue/preview/", selection).json()
        assert expected_body_diff in detailed["diff"]["body_unified"]
        if detailed["diff"]["title_changed"]:
            assert f"+{title}\n\\ No newline at end of file\n" in detailed["diff"]["title_unified"]
        assert detailed["proposed"]["body"] == body_text
        accepted = _decide(
            client,
            decision="accept",
            **selection,
            preview_token=detailed["preview_token"],
            base_version=detailed["base"]["version"],
        )
        assert accepted.status_code == 200
        assert client.get(f"{BASE}pages/full/").json()["body"] == body_text

    from organization_knowledge.models import BrainPageEdit

    # Identical proposals remain distinguishable by their persisted revision links.
    set_current_organization_id(str(org.id))
    untouched = brain_review.propose_page_edit(
        ctx, slug="full", title=title, body=body_text, reason="Same bytes"
    )
    committed = brain_review.propose_page_edit(
        ctx, slug="full", title=title, body=body_text, reason="Same bytes"
    )
    result = _preview_then_accept(client, page_id=page_id, edit_id=committed["edit_id"])
    assert result.status_code == 200 and result.json()["accepted_claims"] == []
    version = result.json()["revision_version"]
    rows = client.get(f"{BASE}pages/full/history/").json()["revisions"]
    exact = next(row for row in rows if row["version"] == version)
    assert exact["accepted_proposals"] == [{"kind": "edit", "proposal_id": committed["edit_id"]}]
    assert untouched["edit_id"] not in str(rows)
    restored = client.post(
        f"{BASE}pages/full/restore/",
        {"version": 1, "reason": "Restore frozen original"},
        format="json",
    )
    assert restored.status_code == 200
    rows = client.get(f"{BASE}pages/full/history/").json()["revisions"]
    assert rows[0]["accepted_proposals"] == []
    assert next(row for row in rows if row["version"] == version) == exact

    # Deliberately malformed legacy relations must not export foreign proposal identities.
    _propose(org, "other-history")
    _propose(world["b"], "foreign-history")
    set_current_organization_id(str(org.id))
    other_page = BrainPage.objects.for_organization(org.id).get(slug="other-history")
    set_current_organization_id(str(world["b"].id))
    foreign_page = BrainPage.objects.for_organization(world["b"].id).get(slug="foreign-history")
    set_current_organization_id(str(org.id))
    revision = BrainPageRevision.objects.for_organization(org.id).get(id=exact["revision_id"])
    for wrong_page, wrong_org in [(other_page, org), (foreign_page, world["b"])]:
        set_current_organization_id(str(wrong_org.id))
        BrainPageEdit.objects.for_organization(wrong_org.id).create(
            organization=wrong_org,
            page=wrong_page,
            status=BrainPageEdit.Status.ACCEPTED,
            revision=revision,
            base_version=1,
            title="Unrelated",
            body="private",
            reason="Wrong page link",
            proposed_by="aria:writer",
        )
        wrong_claim = BrainClaim.objects.for_organization(wrong_org.id).create(
            organization=wrong_org,
            page=wrong_page,
            text="Foreign claim",
            source_ref="native:foreign",
            observed_at=timezone.now(),
        )
        set_current_organization_id(str(org.id))
        BrainReviewDecision.objects.for_organization(org.id).bulk_create(
            [
                BrainReviewDecision(
                    organization=org,
                    page_id=page_id,
                    claim=wrong_claim,
                    revision=revision,
                    actor_id="user:test",
                    outcome=BrainReviewDecision.Outcome.ACCEPTED,
                )
            ]
        )
    for status in (BrainPageEdit.Status.PROPOSED, BrainPageEdit.Status.DISMISSED):
        BrainPageEdit.objects.for_organization(org.id).create(
            organization=org,
            page_id=page_id,
            status=status,
            revision=revision,
            base_version=1,
            title="Not accepted",
            body="private",
            reason="Not accepted",
            proposed_by="aria:writer",
        )
    rows = _client(world["member"], org).get(f"{BASE}pages/full/history/").json()["revisions"]
    assert next(row for row in rows if row["version"] == version) == exact


def test_preview_http_binding_parsing_and_inaccessible_order(world):
    org = world["a"]
    _propose(org, "parse")
    _propose(org, "other")
    client = _client(world["admin"], org)
    page_id = _page_id(client, "parse")
    binding = _preview_binding(client, page_id=page_id)
    for fields, expected in [
        ({}, 400),
        ({"preview_token": "bad", "base_version": 0}, 400),
        ({**binding, "base_version": True}, 400),
        ({**binding, "base_version": "0"}, 400),
        ({**binding, "base_version": -1}, 400),
        ({**binding, "preview_token": []}, 400),
        ({**binding, "preview_token": "bp1:" + "0" * 64}, 409),
        ({**binding, "base_version": 1}, 409),
        ({**binding, "with_claims": False}, 409),
        ({**binding, "with_claims": "false"}, 400),
        ({**binding, "with_claims": 1}, 400),
        ({**binding, "page_slug": "other"}, 400),
        ({**binding, "claim_id": str(uuid.uuid4()), "edit_id": str(uuid.uuid4())}, 400),
    ]:
        response = _decide(client, decision="accept", page_id=page_id, **fields)
        assert response.status_code == expected, (fields, response.content)
    other_id = _page_id(client, "other")
    assert _decide(client, decision="accept", page_id=other_id, **binding).status_code == 409
    for query in [
        {"page_id": page_id, "with_claims": "1"},
        {"page_id": page_id, "claim_id": str(uuid.uuid4()), "with_claims": "true"},
        {"page_id": page_id, "page_slug": "other"},
    ]:
        response = client.get(f"{BASE}review-queue/preview/", query)
        assert response.status_code == 400 and response["Cache-Control"] == "private, no-store"
    for who in ("member", "viewer"):
        response = _client(world[who], org).get(
            f"{BASE}review-queue/preview/", {"page_id": page_id}
        )
        assert response.status_code == 403 and response["Cache-Control"] == "private, no-store"
    assert APIClient().get(f"{BASE}review-queue/preview/", {"page_id": page_id}).status_code in (
        401,
        403,
    )
    other_actor = _client(_user(org, "admin", "second-admin"), org)
    assert _decide(other_actor, decision="accept", page_id=page_id, **binding).status_code == 409
    other = _client(world["admin_b"], world["b"])
    for fields in ({}, {"preview_token": "bad", "base_version": True}, binding):
        denied = _decide(other, decision="accept", page_id=page_id, **fields)
        absent = _decide(other, decision="accept", page_id=str(uuid.uuid4()), **fields)
        assert (denied.status_code, denied.json()) == (404, absent.json())
    set_current_organization_id(str(org.id))
    assert BrainPageRevision.objects.for_organization(org.id).count() == 0
    assert BrainReviewDecision.objects.for_organization(org.id).count() == 0

    # Downgrade BOTH role rows. The current resolver reads the mirror; the
    # flip resolver reads the Membership row. Only one of the two changing
    # would leave the actor an administrator under the other resolver.
    admin_profile = world["admin"].profile
    admin_profile.role = "viewer"
    admin_profile.save(update_fields=["role"])
    admin_membership = Membership.objects.get(organization=org, user=world["admin"])
    admin_membership.role = "viewer"
    admin_membership.save(update_fields=["role", "updated_at"])
    downgraded = _decide(
        _client(world["admin"], org), decision="accept", page_id=page_id, **binding
    )
    assert downgraded.status_code == 403
