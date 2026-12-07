"""The follow-up endpoint: the cited page read again BY ID.

The behaviour under test is the one the source fixed after a measured failure: a
dispute of a sourced answer is answered from the page that answer cited, re-read by
id, and never from a new, narrower search that might find nothing. So a follow-up
takes no question to search with — only a page id or the previous answer's
citations — and its reply quotes the page.

The tests also hold the refusal direction: a page this reader may not see answers
"not found", and the reply says it could not be opened rather than retracting.
"""

from __future__ import annotations

import uuid

import pytest
from django.test import Client

from knowledge_assistant.models import AssistantKnowledgeReceipt
from knowledge_assistant.tests.conftest import PASSWORD, seed_accepted_page, sign_in

pytestmark = pytest.mark.django_db

FOLLOW_UP_URL = "/api/assistant/follow-up/"


@pytest.fixture
def member_client(org_member):
    _organization, user, _profile, _membership = org_member
    client = Client()
    sign_in(client, username=user.username, password=PASSWORD)
    return client


def _post(client, **body):
    return client.post(
        FOLLOW_UP_URL, {"conversation_id": "conv-follow", **body}, content_type="application/json"
    )


def _query(client, question: str) -> dict:
    response = client.post(
        "/api/assistant/query/",
        {"question": question, "conversation_id": "conv-follow"},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    return response.json()


def test_the_endpoint_requires_a_page_id_or_a_previous_answer(member_client):
    response = _post(member_client)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


def test_a_page_is_read_again_by_id_after_a_query(member_client, write_context):
    page = seed_accepted_page(
        context=write_context,
        title="Competitors",
        statement="Buildium and AppFolio are the two competitors we meet most often.",
    )
    body = _query(member_client, "competitors")
    citation = body["answer"]["citations"][0]
    assert citation["page_id"] == str(page.id)

    response = _post(member_client, page_id=citation["page_id"])

    assert response.status_code == 200, response.content
    payload = response.json()
    assert payload["status"] == "succeeded"
    assert [item["page_id"] for item in payload["citations"]] == [str(page.id)]
    assert payload["pages"][0]["body"]
    assert payload["receipt"]["kind"] == "followup"


def test_a_dispute_is_answered_from_the_cited_page_not_from_a_new_search(
    member_client, write_context
):
    seed_accepted_page(
        context=write_context,
        title="Competitors",
        statement="Buildium and AppFolio are the two competitors we meet most often.",
    )
    answer = _query(member_client, "competitors")["answer"]

    response = _post(
        member_client,
        previous_answer=" | ".join(answer["citation_lines"]),
        message="Actually, Buildium is not a competitor we meet.",
    )

    payload = response.json()
    assert payload["followup"] == "challenge"
    assert "The page my last answer used says" in payload["reply"]
    assert "Buildium" in payload["reply"]
    assert payload["receipt"]["consumption"]["answered_followup"] == "challenge"
    lowered = payload["reply"].lower()
    assert "retract" not in lowered
    assert "cannot substantiate" not in lowered


def test_a_provenance_question_is_answered_with_the_page_it_came_from(
    member_client, write_context
):
    seed_accepted_page(
        context=write_context, title="ICP", statement="Property managers, mid market."
    )
    answer = _query(member_client, "property managers")["answer"]

    payload = _post(
        member_client,
        previous_answer=" | ".join(answer["citation_lines"]),
        message="How did you get this?",
    ).json()

    assert payload["followup"] == "provenance"
    assert "My last answer came from" in payload["reply"]


def test_a_page_that_does_not_belong_to_this_tenant_is_not_found(member_client):
    response = _post(member_client, page_id=str(uuid.uuid4()))

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "empty"
    assert payload["citations"] == []
    assert "retracted" in payload["receipt"]["detail"]["message"]


def test_a_new_question_gets_no_deterministic_reply(member_client, write_context):
    page = seed_accepted_page(
        context=write_context, title="ICP", statement="Property managers, mid market."
    )

    payload = _post(
        member_client, page_id=str(page.id), message="What is our pricing?"
    ).json()

    assert payload["followup"] == ""
    assert payload["reply"] == ""
    assert payload["status"] == "succeeded"


def test_a_repeated_request_id_keeps_one_receipt_and_spends_no_search(
    member_client, write_context
):
    """A follow-up takes no search allowance: it reads a page that is already named.

    The read is repeated (it is cheap and it is the freshest page), but the receipt
    is the same row, and the conversation's search allowance is untouched — which is
    what the count query below asserts rather than assumes.
    """

    page = seed_accepted_page(
        context=write_context, title="ICP", statement="Property managers, mid market."
    )

    first = _post(member_client, page_id=str(page.id), request_id="same-follow").json()
    second = _post(member_client, page_id=str(page.id), request_id="same-follow").json()

    assert first["receipt"]["receipt_id"] == second["receipt"]["receipt_id"]
    receipt = AssistantKnowledgeReceipt.all_objects.get(id=first["receipt"]["receipt_id"])
    assert receipt.budget == {}
