"""Enable row-level security on this app's organization-scoped tables.

The build's tenancy policy is the advisory one: rows are scoped to
``app.org_id`` when the request middleware binds it, and every row stays visible
when nothing is bound, so sign-in can read before an organization is known. The
policy text, the suffix and the table list follow ``tenancy.rls`` and the
tenancy app's own initial migration.

WHY THIS MIGRATION IS IN THIS APP. The tenancy migration names its two tables
literally and says any other app that introduces an organization-scoped table
ships its own migration. These are this app's three tables. Keeping the DDL here
means installing the provider layer does not silently leave three
organization-scoped tables without the policy the rest of the build assumes.

WHY THE PREDICATE IS INLINE. A historical migration that imported a mutable
module could emit different SQL on a fresh database than on an already-migrated
one. The literal below is copied; ``test_rls_migration.py`` asserts it still
equals ``tenancy.rls.RLS_POLICY_USING`` and that the table list is exactly the
organization-scoped models this app declares.

PostgreSQL only. SQLite and other backends skip it, so the app's own test suite
runs anywhere; the tenancy suite proves the predicate on a non-owner role.
"""

from __future__ import annotations

from django.db import migrations

#: Tables this app creates with a literal ``organization_id`` column.
TENANT_TABLES: tuple[str, ...] = (
    "binah_providers_providersettings",
    "binah_providers_observationperiodread",
    "binah_providers_privatenote",
)

#: Copied from ``tenancy.rls.RLS_POLICY_USING``; a test keeps the two equal.
POLICY_USING = (
    "organization_id::text = current_setting('app.org_id', true) "
    "OR current_setting('app.org_id', true) IS NULL "
    "OR current_setting('app.org_id', true) = ''"
)

POLICY_SUFFIX = "_tenant_isolation"


def _policy_name(table: str) -> str:
    return f"{table}{POLICY_SUFFIX}"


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


def _is_postgres(schema_editor) -> bool:
    return schema_editor.connection.vendor == "postgresql"


def apply_forward(apps, schema_editor) -> None:  # noqa: ARG001 - Django's signature
    if not _is_postgres(schema_editor):
        return
    with schema_editor.connection.cursor() as cursor:
        for table in TENANT_TABLES:
            cursor.execute(_enable_sql(table))


def apply_reverse(apps, schema_editor) -> None:  # noqa: ARG001 - Django's signature
    if not _is_postgres(schema_editor):
        return
    with schema_editor.connection.cursor() as cursor:
        for table in reversed(TENANT_TABLES):
            cursor.execute(_disable_sql(table))


class Migration(migrations.Migration):
    # No dependency on the tenancy app: the DDL below is order-independent, and
    # this app must migrate on a deployment that does not install tenancy at all.
    dependencies = [
        ("binah_providers", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(apply_forward, apply_reverse),
    ]
