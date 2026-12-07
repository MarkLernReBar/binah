"""Give the single-flight lease table a role-scoped allow-all policy for ``cc_app``.

WHY. The out-of-band ``ensure_rls`` event trigger enables row level security on
every new table in ``public``, so ``task_outbox_dispatchersingleflightlease``
(created by ``0009``) has RLS on. No migration added a policy. Under the
non-owner application role ``cc_app`` the dispatcher lease upsert is therefore
refused, and the three lease-guarded beat jobs stop on the shared database.

THE RULING (2026-10-18, decision brief D1, option A). Add ``FOR ALL TO cc_app
USING (true) WITH CHECK (true)``. The table is cell-global: a lease row holds
only a job key, a token and an expiry, and belongs to no organization. Operator
SQL alone was rejected because a new database regrows the gap. ``DISABLE ROW
LEVEL SECURITY`` was rejected because the 2026-09-05 ruling says an exemption is
a policy. This migration therefore issues no ENABLE, FORCE or DISABLE statement.

THE ROLE GUARD. A database that runs this migration before ``cc_app`` exists
skips the policy and logs a NOTICE that names the table and the role. Django
does not rerun an applied migration, so recovery is ``migrate task_outbox 0009``
then ``migrate task_outbox``, or the same guarded statement as operator SQL.

THE POLICY NAME. It ends in ``_cc_app_access``, not in a tenant-isolation suffix,
so the RLS readback never counts this policy as tenant isolation. The SQL names
the table bare, never double-quoted, so the org-read tripwire stays silent. It
contains no ``%`` either, so it runs unchanged with or without client-side
parameter interpolation.
"""

from __future__ import annotations

from django.db import migrations

#: The non-owner application login role. Pinned as a literal by the ruling.
APPLICATION_ROLE = "cc_app"

#: Pinned as a literal; deliberately outside ``RLS_POLICY_SUFFIXES``.
POLICY_NAME = "task_outbox_dispatchersingleflightlease_cc_app_access"

_TABLE = "task_outbox_dispatchersingleflightlease"


def _sql_literal(value: str) -> str:
    """Quote ``value`` as a PostgreSQL string literal."""

    return "'" + value.replace("'", "''") + "'"


def _policy_sql(role: str) -> tuple[str, str]:
    """Return ``(forward, reverse)`` SQL for the allow-all policy granted to ``role``.

    Identifiers go through ``quote_ident`` on the server, so no role or policy
    name needs Python-side identifier quoting.
    """

    role_literal = _sql_literal(role)
    policy_literal = _sql_literal(POLICY_NAME)
    skip_message = _sql_literal(
        f"{_TABLE}: role {role} does not exist; policy {POLICY_NAME} was not created"
    )
    forward = f"""
DO $policy$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {role_literal}) THEN
        EXECUTE 'DROP POLICY IF EXISTS ' || quote_ident({policy_literal})
            || ' ON {_TABLE}';
        EXECUTE 'CREATE POLICY ' || quote_ident({policy_literal})
            || ' ON {_TABLE} FOR ALL TO ' || quote_ident({role_literal})
            || ' USING (true) WITH CHECK (true)';
    ELSE
        RAISE NOTICE USING MESSAGE = {skip_message};
    END IF;
END
$policy$;
"""
    reverse = f"""
DO $policy$
BEGIN
    EXECUTE 'DROP POLICY IF EXISTS ' || quote_ident({policy_literal}) || ' ON {_TABLE}';
END
$policy$;
"""
    return forward, reverse


FORWARD_SQL, REVERSE_SQL = _policy_sql(APPLICATION_ROLE)


def _create_policy(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(FORWARD_SQL, params=None)


def _drop_policy(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(REVERSE_SQL, params=None)


class Migration(migrations.Migration):
    dependencies = [
        ("task_outbox", "0009_dispatchersingleflightlease"),
    ]

    operations = [
        migrations.RunPython(_create_policy, _drop_policy),
    ]
