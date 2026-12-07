"""The proposal endpoint: submitted knowledge waits, and is never served as knowledge.

The three boundaries the source drew, each with a test here:

* a proposal is created ``proposed`` and is NOT readable through the accepted-page
  door — the endpoint reports that readback, so the claim is data, not a comment;
* a conversation may file at most three;
* something that reads like a personal preference is refused with the reason,
  because a shared Brain page is the wrong place for it.

Plus the permission split the product already has: filing is a write, so a viewer is
refused; searching is not, so a viewer is not.
"""

from __future__ import annotations

import uuid

import pytest
from django.contrib.auth.models import User
from django.test import Client

from users.models import Organization
from users.tests.factories import make_membership, make_profile

from knowledge_assistant.models import AssistantKnowledgeReceipt
from knowledge_assistant.proposals import MAX_PROPOSALS_PER_CONVERSATION
from knowledge_assistant.tests.conftest import PASSWORD, sign_in

pytestmark = pytest.mark.django_db

PROPOSAL_URL = "/api/assistant/proposals/"
QUERY_URL = "/api/assistant/query/"


@pytest.fixture
def member_client(org_member):
    _organization, user, _profile, _membership = org_member
    client = Client()
    sign_in(client, username=user.username, password=PASSWORD)
    return client


def _post(client, **body):
    return client.post(
        PROPOSAL_URL, {"conversation_id": "conv-propose", **body}, content_type="application/json"
    )


def test_a_proposal_is_created_proposed_and_not_readable_as_knowledge(member_client):
    response = _post(
        member_client,
        title="Renewal discount rule",
        statement="Renewals above twenty thousand get a five percent discount.",
        source_note="AE discovery call",
    )

    assert response.status_code == 201, response.content
    body = response.json()
    assert body["proposal"]["status"] == "proposed"
    assert body["proposal"]["activates_knowledge"] is False
    assert body["proposal"]["review_url"] == "/knowledge?view=brain"
    assert body["readable_as_accepted"] is False
    assert body["receipt"]["proves"]
    assert any("not readable" in line for line in body["receipt"]["proves"])


def test_a_proposal_is_not_served_by_the_query_endpoint(member_client):
    _post(
        member_client,
        title="Renewal discount rule",
        statement="Renewals above twenty thousand get a five percent discount.",
    )

    answer = member_client.post(
        QUERY_URL,
        {"question": "renewal discount", "conversation_id": "conv-propose"},
        content_type="application/json",
    ).json()["answer"]

    assert answer["status"] == "empty"
    assert answer["citations"] == []


def test_the_conversation_may_file_only_three_proposals(member_client):
    for index in range(MAX_PROPOSALS_PER_CONVERSATION):
        response = _post(
            member_client,
            title=f"Rule {index}",
            statement=f"Fact number {index} about how the team works here.",
            request_id=f"prop-{index}",
        )
        assert response.status_code == 201, response.content

    refused = _post(
        member_client,
        title="One too many",
        statement="A fourth fact that should not be filed at all.",
        request_id="prop-over",
    )

    assert refused.status_code == 429
    assert refused.json()["error"]["code"] == "proposal_limit_reached"


def test_a_personal_preference_is_refused_with_its_reason(member_client):
    response = _post(
        member_client,
        title="My brief format",
        statement="Keep my briefs to three bullets and never use em dashes for me.",
    )

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "personal_preference_detected"
    assert "personal preference" in error["message"].lower()


def test_a_repeated_request_id_files_one_proposal(member_client):
    first = _post(
        member_client,
        title="Renewal discount rule",
        statement="Renewals above twenty thousand get a five percent discount.",
        request_id="same-proposal",
    ).json()
    second = _post(
        member_client,
        title="Renewal discount rule",
        statement="Renewals above twenty thousand get a five percent discount.",
        request_id="same-proposal",
    ).json()

    assert second["replayed"] is True
    assert second["proposal"]["page_id"] == first["proposal"]["page_id"]
    # One receipt for the conversation, one page filed.
    assert AssistantKnowledgeReceipt.all_objects.filter(kind="proposal").count() == 1


def test_a_viewer_may_not_file_a_proposal(write_context):
    organization = Organization.objects.get(id=write_context.organization_id)
    viewer = User.objects.create_user(
        username=f"viewer-{uuid.uuid4().hex[:8]}@example.test",
        email=f"viewer-{uuid.uuid4().hex[:8]}@example.test",
        password=PASSWORD,
    )
    make_profile(organization=organization, user=viewer, role="viewer")
    make_membership(organization=organization, user=viewer, role="viewer")
    client = Client()
    sign_in(client, username=viewer.username, password=PASSWORD)

    response = _post(
        client,
        title="Renewal discount rule",
        statement="Renewals above twenty thousand get a five percent discount.",
    )

    assert response.status_code == 403


def test_a_title_or_statement_too_short_to_be_knowledge_is_refused(member_client):
    response = _post(member_client, title="ok", statement="too short")

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
