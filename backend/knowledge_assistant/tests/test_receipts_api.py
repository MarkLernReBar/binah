"""The receipt log: readable by its own tenant, append-only in Python and in Postgres.

A receipt is the evidence a turn leaves. So the tests are about the properties that
make it evidence rather than a log line:

* a receipt of another tenant is "not found", never "forbidden" — the product does
  not confirm that an id it will not serve exists;
* an update is refused by the model AND by a database trigger, because the Python
  guard is not the boundary;
* the table is under strict row-level security, forced even for its owner: that is a
  schema fact this suite can read from ``pg_catalog``, and asserting it is stronger
  than asserting that the settings file mentions it.
"""

from __future__ import annotations

import uuid

import pytest
from django.db import connection, transaction
from django.test import Client

from users.tests.factories import make_member

from knowledge_assistant.models import AssistantKnowledgeReceipt
from knowledge_assistant.tests.conftest import PASSWORD, seed_accepted_page, sign_in

pytestmark = pytest.mark.django_db

RECEIPTS_URL = "/api/assistant/receipts/"
QUERY_URL = "/api/assistant/query/"


@pytest.fixture
def member_client(org_member):
    _organization, user, _profile, _membership = org_member
    client = Client()
    sign_in(client, username=user.username, password=PASSWORD)
    return client


def _answer(client, question: str = "property managers", conversation_id: str = "conv-receipt"):
    response = client.post(
        QUERY_URL,
        {"question": question, "conversation_id": conversation_id},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    return response.json()


def test_a_receipt_can_be_read_back_by_its_own_tenant(member_client, write_context):
    seed_accepted_page(context=write_context, title="ICP", statement="Property managers.")
    body = _answer(member_client)
    receipt_id = body["receipt"]["receipt_id"]

    response = member_client.get(f"{RECEIPTS_URL}{receipt_id}/")

    assert response.status_code == 200
    payload = response.json()
    assert payload["receipt_id"] == receipt_id
    assert payload["kind"] == "answer"
    assert payload["served_page_ids"] == [body["answer"]["citations"][0]["page_id"]]
    assert payload["question_hash"]


def test_another_tenants_receipt_is_not_found(member_client, write_context):
    seed_accepted_page(context=write_context, title="ICP", statement="Property managers.")
    _answer(member_client)

    other_organization, other_user, _profile, _membership = make_member(role="user")
    from knowledge_assistant.scope import resolve_assistant_scope
    from knowledge_assistant.receipts import record_receipt

    other_scope = resolve_assistant_scope(organization=other_organization, user=other_user)
    foreign = record_receipt(
        scope=other_scope,
        conversation_id="their-conversation",
        kind="answer",
        operation="search_accepted_pages",
        request_id=f"their-request-{uuid.uuid4().hex}",
        purpose="assistant_knowledge_query",
        status="empty",
    )

    response = member_client.get(f"{RECEIPTS_URL}{foreign.id}/")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_a_malformed_receipt_id_is_not_found(member_client):
    response = member_client.get(f"{RECEIPTS_URL}{uuid.uuid4()}/")

    assert response.status_code == 404


def test_the_log_lists_this_conversations_receipts_newest_first(member_client, write_context):
    seed_accepted_page(context=write_context, title="ICP", statement="Property managers.")
    first = _answer(member_client, conversation_id="conv-a")
    second = _answer(member_client, conversation_id="conv-a")

    response = member_client.get(RECEIPTS_URL, {"conversation_id": "conv-a", "kind": "answer"})

    assert response.status_code == 200
    payload = response.json()
    ids = [row["receipt_id"] for row in payload["receipts"]]
    assert ids == [second["receipt"]["receipt_id"], first["receipt"]["receipt_id"]]
    assert payload["count"] == 2


def test_the_log_is_bounded_and_refuses_a_bad_kind(member_client):
    assert member_client.get(RECEIPTS_URL, {"limit": 500}).status_code == 400
    assert member_client.get(RECEIPTS_URL, {"kind": "not-a-kind"}).status_code == 400


def test_the_model_refuses_to_rewrite_a_receipt(member_client, write_context):
    seed_accepted_page(context=write_context, title="ICP", statement="Property managers.")
    receipt_id = _answer(member_client)["receipt"]["receipt_id"]
    row = AssistantKnowledgeReceipt.all_objects.get(id=receipt_id)

    row.status = AssistantKnowledgeReceipt.Status.DENIED
    with pytest.raises(ValueError):
        row.save()
    with pytest.raises(ValueError):
        row.delete()


def test_the_database_refuses_to_rewrite_a_receipt(member_client, write_context):
    seed_accepted_page(context=write_context, title="ICP", statement="Property managers.")
    receipt_id = _answer(member_client)["receipt"]["receipt_id"]

    with pytest.raises(Exception) as raised:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE knowledge_assistant_assistantknowledgereceipt "
                    "SET status = 'denied' WHERE id = %s",
                    [receipt_id],
                )
    assert "append-only" in str(raised.value).lower()


def test_the_receipt_table_is_under_forced_row_level_security():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = %s",
            ["knowledge_assistant_assistantknowledgereceipt"],
        )
        enabled, forced = cursor.fetchone()
        cursor.execute(
            "SELECT polname FROM pg_policy WHERE polrelid = %s::regclass",
            ["knowledge_assistant_assistantknowledgereceipt"],
        )
        policies = [row[0] for row in cursor.fetchall()]

    assert enabled is True
    assert forced is True
    assert "knowledge_assistant_receipt_tenant_isolation" in policies


def test_an_unauthenticated_caller_cannot_read_receipts():
    response = Client().get(RECEIPTS_URL)

    assert response.status_code in {401, 403}
