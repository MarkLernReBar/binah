"""Fail-closed tenant isolation for this app's two tables.

These tables hold a provider credential (sealed) and the material a workspace has
offered to its own review queue. Both are tenant data, so the policy here is the
STRICT one used by ``organization_knowledge`` rather than the advisory one used by
``binah_providers``: when no organization is bound the table answers nothing, and
``FORCE ROW LEVEL SECURITY`` applies the policy to the table owner too, so a
mis-scoped connection cannot read another tenant's rows just because Django
created the tables.

Consequence, stated because it is load-bearing: every read and write in
``connected_sources`` must run inside a transaction that bound ``app.org_id``
first (``connected_sources.scope.bind_organization``). That is true of the HTTP
routes (the tenant middleware binds) and of every unit in the pull loop. An
unbound read is deliberately empty rather than an error, which is why the code
binds explicitly instead of assuming a request is the only caller.

WHY THE PREDICATE IS INLINE. A historical migration that imported a mutable
module could emit different SQL on a fresh database than on an already-migrated
one; ``test_rls_migration`` keeps the copy equal to what the tests expect and the
table list equal to the app's organization-scoped models.

PostgreSQL only. Other backends skip it, so the app imports and its non-database
tests run anywhere.
"""

from __future__ import annotations

from django.db import migrations

#: Tables this app creates with a literal ``organization_id`` column.
TENANT_TABLES: tuple[str, ...] = (
    "connected_sources_sourceconnection",
    "connected_sources_sourceitemproposal",
)

#: The strict predicate: visible only when the bound organization matches.
POLICY_USING = "organization_id::text = current_setting('app.org_id', true)"

POLICY_SUFFIX = "_tenant_isolation"


def _policy_name(table: str) -> str:
    return f"{table}{POLICY_SUFFIX}"


def _enable_sql(table: str) -> str:
    policy = _policy_name(table)
    return (
        f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY;\n'
        f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY;\n'
        f'DROP POLICY IF EXISTS "{policy}" ON "{table}";\n'
        f'CREATE POLICY "{policy}" ON "{table}"\n'
        f"  USING ({POLICY_USING})\n"
        f"  WITH CHECK ({POLICY_USING});"
    )


def _disable_sql(table: str) -> str:
    policy = _policy_name(table)
    return (
        f'DROP POLICY IF EXISTS "{policy}" ON "{table}";\n'
        f'ALTER TABLE "{table}" NO FORCE ROW LEVEL SECURITY;\n'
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
    dependencies = [
        ("connected_sources", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(apply_forward, apply_reverse),
    ]
