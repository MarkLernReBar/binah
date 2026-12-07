"""The grounded query endpoint, over real tables and the real read doors.

What these tests hold the endpoint to:

* an anonymous caller reads nothing;
* an accepted page is cited, with its id in the path, after passing the accepted-only
  and visibility doors;
* another tenant's accepted page is invisible — not "forbidden", absent;
* a question nothing answers comes back ``200`` with ``status: empty`` and a sentence,
  because an empty result is a result;
* the conversation's searches are bounded, and the refusal is a typed 429;
* every answer writes one append-only receipt naming the pages it served.
"""

from __future__ import annotations

import uuid

import pytest
from django.contrib.auth.models import User
from django.test import Client

from users.models import Organization
from users.tests.factories import make_membership, make_profile

from knowledge_assistant.models import AssistantKnowledgeReceipt
from knowledge_assistant.tests.conftest import PASSWORD, seed_accepted_page, sign_in

pytestmark = pytest.mark.django_db

QUERY_URL = "/api/assistant/query/"


@pytest.fixture
def member_client(org_member):
    _organization, user, _profile, _membership = org_member
    client = Client()
    sign_in(client, username=user.username, password=PASSWORD)
    return client, org_member


def _post(client, **body):
    payload = {"conversation_id": "conv-1", **body}
    return client.post(QUERY_URL, payload, content_type="application/json")


def test_an_anonymous_caller_is_refused():
    response = Client().post(
        QUERY_URL,
        {"question": "who is our ICP", "conversation_id": "conv-1"},
        content_type="application/json",
    )

    assert response.status_code in {401, 403}


def test_an_accepted_page_is_cited_with_its_id_in_the_path(member_client, write_context):
    client, (_organization, _user, _profile, _membership) = member_client
    page = seed_accepted_page(
        context=write_context,
        title="ICP",
        statement="Mid-market property managers with 200 to 2000 units.",
    )

    response = _post(client, question="property managers")

    assert response.status_code == 200, response.content
    body = response.json()
    assert body["answer"]["status"] == "grounded"
    citations = body["answer"]["citations"]
    assert [citation["page_id"] for citation in citations] == [str(page.id)]
    assert citations[0]["path"] == f"/knowledge?page=brain:{page.id}"
    assert citations[0]["authority"] == "accepted"
    assert citations[0]["claim_ids"]
    assert body["receipt"]["served_page_ids"] == [str(page.id)]
    assert body["receipt"]["status"] == "grounded"
    assert body["receipt"]["kind"] == "answer"


def test_a_proposed_page_is_never_cited(member_client, write_context):
    client, (_organization, _user, _profile, _membership) = member_client
    seed_accepted_page(
        context=write_context,
        title="Unreviewed pricing rule",
        statement="We always discount fifteen percent for renewals.",
        accept=False,
    )

    response = _post(client, question="discount renewals")

    assert response.status_code == 200
    body = response.json()
    assert body["answer"]["status"] == "empty"
    assert body["answer"]["citations"] == []
    assert body["answer"]["empty_content"].startswith("Not recorded")


def test_another_tenants_page_is_absent_not_forbidden(member_client, org_admin):
    client, (_organization, _user, _profile, _membership) = member_client
    from organization_knowledge.services import READ_PERMISSION, WRITE_PERMISSION, KnowledgeRequestContext

    other_organization = org_admin[0]
    other_context = KnowledgeRequestContext._build(
        organization=other_organization,
        actor_id=f"user:{org_admin[1].pk}",
        permission_scope=(READ_PERMISSION, WRITE_PERMISSION),
        purpose="knowledge_assistant_tests_seed",
        request_id=f"seed:{uuid.uuid4().hex}",
    )
    seed_accepted_page(
        context=other_context,
        title="Their internal pricing",
        statement="Our competitor contract floor is ten thousand per year.",
    )

    response = _post(client, question="contract floor")

    assert response.status_code == 200
    body = response.json()
    assert body["answer"]["citations"] == []
    assert all("Their internal pricing" not in line for line in body["answer"]["citation_lines"])


def test_the_answer_carries_what_it_proves_and_what_it_does_not(member_client, write_context):
    client, _member = member_client
    seed_accepted_page(
        context=write_context, title="ICP", statement="Property managers, mid market."
    )

    body = _post(client, question="property managers").json()

    assert body["answer"]["proves"]
    assert any("not by meaning" in line for line in body["answer"]["does_not_prove"])
    assert body["receipt"]["proves"] == body["answer"]["proves"]


def test_the_search_allowance_runs_out_and_the_refusal_is_typed(member_client, write_context):
    client, _member = member_client
    seed_accepted_page(context=write_context, title="ICP", statement="Property managers.")

    for index in range(4):
        response = _post(client, question="property managers", request_id=f"req-{index}")
        assert response.status_code == 200, response.content
        assert response.json()["answer"]["allowance"]["remaining"] == 3 - index

    refused = _post(client, question="property managers", request_id="req-over")

    assert refused.status_code == 429
    body = refused.json()
    assert body["error"]["code"] == "search_budget_exhausted"
    assert body["allowance"] == {"limit": 4, "used": 4, "remaining": 0}


def test_a_repeated_request_id_returns_the_stored_receipt_and_spends_one_search(
    member_client, write_context
):
    client, _member = member_client
    seed_accepted_page(context=write_context, title="ICP", statement="Property managers.")

    first = _post(client, question="property managers", request_id="same-id").json()
    second = _post(client, question="property managers", request_id="same-id").json()

    assert first["receipt"]["receipt_id"] == second["receipt"]["receipt_id"]
    assert second["answer"]["allowance"]["remaining"] == 3


def test_the_receipt_is_append_only_and_names_no_question_text(member_client, write_context):
    client, (_organization, _user, _profile, _membership) = member_client
    seed_accepted_page(context=write_context, title="ICP", statement="Property managers.")

    body = _post(client, question="property managers").json()
    receipt_id = body["receipt"]["receipt_id"]

    row = AssistantKnowledgeReceipt.all_objects.get(id=receipt_id)
    assert row.question_hash
    assert "property managers" not in str(row.detail)
    assert row.knowledge_receipt_id is None

    row.status = AssistantKnowledgeReceipt.Status.EMPTY
    with pytest.raises(ValueError):
        row.save()


def test_a_question_longer_than_the_limit_is_refused_before_any_read(member_client):
    client, _member = member_client

    response = _post(client, question="x" * 201)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


def test_a_viewer_may_search(write_context):
    """A search is a POST that only reads, so a viewer is not refused for writing.

    The proposal route, which does write, refuses the same viewer — that is the
    pair of behaviours the two permission classes exist to separate, and the
    proposals suite proves the second half.
    """

    organization = Organization.objects.get(id=write_context.organization_id)
    viewer = User.objects.create_user(
        username=f"viewer-{uuid.uuid4().hex[:8]}@example.test",
        email=f"viewer-{uuid.uuid4().hex[:8]}@example.test",
        password=PASSWORD,
    )
    make_profile(organization=organization, user=viewer, role="viewer")
    make_membership(organization=organization, user=viewer, role="viewer")
    seed_accepted_page(context=write_context, title="ICP", statement="Property managers.")

    viewer_client = Client()
    sign_in(viewer_client, username=viewer.username, password=PASSWORD)
    response = _post(viewer_client, question="property managers")

    assert response.status_code == 200


def test_a_refused_search_leaves_a_denied_receipt_and_spends_no_allowance(
    member_client, write_context
):
    """A refusal is evidence, not a spent search: four refusals leave the allowance intact."""

    client, _member = member_client
    seed_accepted_page(context=write_context, title="ICP", statement="Property managers.")

    for index in range(4):
        client.post(
            QUERY_URL,
            {
                "question": "property managers",
                "conversation_id": "conv-denied",
                "request_id": f"denied-{index}",
            },
            content_type="application/json",
        )

    # Fifth call is refused by the allowance.
    refused = client.post(
        QUERY_URL,
        {
            "question": "property managers",
            "conversation_id": "conv-denied",
            "request_id": "denied-over",
        },
        content_type="application/json",
    )
    assert refused.status_code == 429

    denied = AssistantKnowledgeReceipt.all_objects.filter(
        kind="answer", status=AssistantKnowledgeReceipt.Status.DENIED
    )
    assert denied.count() == 1
    assert denied.first().detail["code"] == "search_budget_exhausted"
    # The four real searches are the only ones the allowance counted.
    assert (
        AssistantKnowledgeReceipt.all_objects.filter(
            conversation_id="conv-denied", kind="answer"
        ).exclude(status=AssistantKnowledgeReceipt.Status.DENIED).count()
        == 4
    )
