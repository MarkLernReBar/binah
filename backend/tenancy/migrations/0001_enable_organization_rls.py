"""Enable PostgreSQL row-level security on this build's tenant tables.

WHAT THIS IS, AND WHAT IT IS NOT. It installs the ADVISORY policy: rows are
scoped to ``app.org_id`` when that setting is bound in the current transaction,
and every row is visible when it is not. That is the source tree's first RLS
migration, and it is the correct starting point for a standalone build because
the pre-auth path -- sign-in -- must read a profile before any organization is
known. A fail-closed policy here would empty that read and break login while
looking like "profile not configured".

The protection it does give is real and is what the tests measure: the request
middleware binds ``app.org_id`` for every authenticated request before the view
runs, so a mis-scoped query INSIDE a request cannot reach another tenant's rows
even if the queryset scoping is wrong.

TABLES ARE NAMED EXPLICITLY, NOT ENUMERATED. A migration that walked
``apps.get_models()`` would emit ``ALTER TABLE`` for models whose tables another
app's migrations have not created yet, and its output would depend on import
order. The two tenant tables this app owns are listed here; any other app that
introduces an organization-scoped table ships its own migration using
``tenancy.rls.build_enable_rls_sql``.

OWNER EXEMPTION, STATED SO NOBODY READS A GREEN SUITE AS ENFORCEMENT: PostgreSQL
exempts a table's owner from its own policies unless ``FORCE ROW LEVEL SECURITY``
is set, and Django creates these tables as the connecting role. On a database
where the application connects as the owner, these policies are inert until the
deployment either connects as a restricted role or FORCEs the tables. The test
suite proves the predicate by running as a non-owner role rather than pretending
the default connection measures it.

Reverse disables RLS, which restores the pre-migration state exactly: these two
tables had no policy before this migration, so there is nothing to recreate.
"""

from __future__ import annotations

from django.db import connection, migrations

#: The tables this build creates with their own ``organization_id``. Kept as a
#: literal so this migration's DDL cannot change because a model changed later.
TENANT_TABLES: tuple[str, ...] = (
    "users_userprofile",
    "users_membership",
)

#: Copied, not imported from ``tenancy.rls``. A historical migration that read a
#: mutable module could emit a different predicate on a fresh database than
#: every already-migrated database holds -- exactly the divergence this file
#: exists to prevent. ``tenancy/tests/test_rls_bind.py`` asserts the two strings
#: agree, so the copy cannot drift silently.
POLICY_USING = (
    "organization_id::text = current_setting('app.org_id', true) "
    "OR current_setting('app.org_id', true) IS NULL "
    "OR current_setting('app.org_id', true) = ''"
)


def _policy_name(table: str) -> str:
    return f"{table}_tenant_isolation"


def _enable_sql(table: str) -> str:
    policy = _policy_name(table)
    return (
        f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY;\n'
        f'DROP POLICY IF EXISTS "{policy}" ON "{table}";\n'
        f'CREATE POLICY "{policy}" ON "{table}"\n'
        f"  USING ({POLICY_USING});"
    )


def _disable_sql(table: str) -> str:
    policy = _policy_name(table)
    return (
        f'DROP POLICY IF EXISTS "{policy}" ON "{table}";\n'
        f'ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY;'
    )


def _apply_forward(apps, schema_editor) -> None:
    if connection.vendor != "postgresql":
        return
    sql = "\n".join(_enable_sql(table) for table in TENANT_TABLES)
    if sql.strip():
        schema_editor.execute(sql)


def _apply_reverse(apps, schema_editor) -> None:
    if connection.vendor != "postgresql":
        return
    sql = "\n".join(_disable_sql(table) for table in reversed(TENANT_TABLES))
    if sql.strip():
        schema_editor.execute(sql)


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(_apply_forward, _apply_reverse),
    ]
