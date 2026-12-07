"""Tenant isolation proven as the database enforces it, not as the ORM hopes.

The other suites read the receipt table through Django's own connection, which in a
test run is a superuser and therefore EXEMPT from row-level security. That is a blind
spot in the instrument, not a property of the policy, so this file measures the policy
with a second, unprivileged connection:

1. create a login role with ``NOBYPASSRLS`` and no table ownership;
2. write one receipt for each of two organizations (committed, so the second
   connection can see them);
3. read the table as that role with no ``app.org_id`` bind — every row must be
   invisible, which is what "fail closed" means;
4. read it again with each organization bound — exactly that organization's row.

The same proof covers the append-only trigger, which the owner exemption does not
affect: a trigger fires for every role.
"""

from __future__ import annotations

import uuid

import psycopg
import pytest
from django.db import connection

from users.tests.factories import make_member

from knowledge_assistant.models import AssistantKnowledgeReceipt
from knowledge_assistant.receipts import record_receipt
from knowledge_assistant.scope import resolve_assistant_scope

pytestmark = pytest.mark.django_db(transaction=True)

PROBE_ROLE = "knowledge_assistant_probe"
PROBE_PASSWORD = "probe-password-not-a-secret"
TABLE = "knowledge_assistant_assistantknowledgereceipt"


def _dsn(user: str, password: str) -> dict[str, object]:
    settings_dict = connection.settings_dict
    return {
        "dbname": settings_dict["NAME"],
        "user": user,
        "password": password,
        "host": settings_dict["HOST"] or "localhost",
        "port": settings_dict["PORT"] or 5432,
        # The probe must never silently inherit the test client's session settings.
        "options": "-c search_path=public",
    }


@pytest.fixture(scope="session")
def probe_role(django_db_setup, django_db_blocker):
    """A non-superuser, non-owner login role that may read and write the table.

    Created outside any test transaction (role DDL is cluster-wide and cannot run
    inside a transaction block), with its own autocommit superuser connection.
    """

    with django_db_blocker.unblock():
        superuser = connection.settings_dict
        with psycopg.connect(
            dbname=superuser["NAME"],
            user=superuser["USER"],
            password=superuser["PASSWORD"],
            host=superuser["HOST"] or "localhost",
            port=superuser["PORT"] or 5432,
            autocommit=True,
        ) as admin:
            with admin.cursor() as cursor:
                cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [PROBE_ROLE])
                if cursor.fetchone() is None:
                    # DDL takes no bind parameters, so the literal is composed here.
                    # The value is a test constant, never caller input.
                    cursor.execute(
                        f"CREATE ROLE {PROBE_ROLE} LOGIN PASSWORD '{PROBE_PASSWORD}' "
                        "NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"
                    )
                cursor.execute(f"GRANT USAGE ON SCHEMA public TO {PROBE_ROLE}")
                cursor.execute(f"GRANT SELECT, DELETE ON {TABLE} TO {PROBE_ROLE}")
    return PROBE_ROLE


def _receipt_for(organization, user) -> AssistantKnowledgeReceipt:
    scope = resolve_assistant_scope(organization=organization, user=user)
    return record_receipt(
        scope=scope,
        conversation_id="probe-conversation",
        kind="answer",
        operation="search_accepted_pages",
        request_id=f"probe-{uuid.uuid4().hex}",
        purpose="assistant_knowledge_query",
        status="empty",
    )


def test_an_unprivileged_reader_sees_no_receipt_without_an_organization_bind(probe_role):
    first = make_member(role="user")
    second = make_member(role="user")
    mine = _receipt_for(first[0], first[1])
    theirs = _receipt_for(second[0], second[1])

    with psycopg.connect(**_dsn(probe_role, PROBE_PASSWORD)) as probe:
        with probe.cursor() as cursor:
            cursor.execute(f"SELECT count(*) FROM {TABLE}")
            unbound = cursor.fetchone()[0]
        with probe.transaction():
            with probe.cursor() as cursor:
                cursor.execute("SELECT set_config('app.org_id', %s, true)", [str(first[0].id)])
                cursor.execute(f"SELECT id::text FROM {TABLE}")
                bound_first = {row[0] for row in cursor.fetchall()}
        with probe.transaction():
            with probe.cursor() as cursor:
                cursor.execute("SELECT set_config('app.org_id', %s, true)", [str(second[0].id)])
                cursor.execute(f"SELECT id::text FROM {TABLE}")
                bound_second = {row[0] for row in cursor.fetchall()}

    assert unbound == 0, "an unbound read must see nothing: the policy is fail-closed"
    assert bound_first == {str(mine.id)}
    assert bound_second == {str(theirs.id)}


def test_the_append_only_trigger_bites_an_unprivileged_writer(probe_role):
    organization, user, _profile, _membership = make_member(role="user")
    receipt = _receipt_for(organization, user)

    with psycopg.connect(**_dsn(probe_role, PROBE_PASSWORD)) as probe:
        # SQLSTATE 55006 arrives as ``ObjectInUse``; the message is the guard's own.
        with pytest.raises(psycopg.Error) as raised:
            with probe.transaction():
                with probe.cursor() as cursor:
                    cursor.execute(
                        "SELECT set_config('app.org_id', %s, true)", [str(organization.id)]
                    )
                    cursor.execute(f"DELETE FROM {TABLE} WHERE id = %s", [str(receipt.id)])

    assert "append-only" in str(raised.value).lower()
