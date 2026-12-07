"""The schema side of the app: migrations agree with the models, and RLS covers them.

WHY THIS IS A TEST AND NOT A REVIEW STEP. A model edited without a migration fails on
a fresh database and passes on every already-migrated one -- the worst possible
direction. And a table whose name changes silently loses its row policy, because the
policy is installed by name. Both are mechanical, so both are asserted.
"""

from __future__ import annotations

import io
from importlib import import_module

from django.core.management import call_command
from django.test import TestCase

from tenancy.rls import build_disable_rls_sql, build_enable_rls_sql, rls_policy_name

from knowledge_inputs.models import (
    KnowledgeInputBinding,
    KnowledgeInputEvent,
    KnowledgeOutputBinding,
)


class MigrationConsistencyTests(TestCase):
    """``TestCase``, not ``SimpleTestCase``: ``makemigrations`` reads the recorder table.

    It is still a read-only check -- ``--check --dry-run`` writes no migration file
    and no schema change.
    """

    def test_no_model_change_is_waiting_for_a_migration(self):
        """``makemigrations --check`` must find nothing pending for this app."""

        output = io.StringIO()
        try:
            call_command(
                "makemigrations",
                "knowledge_inputs",
                "--check",
                "--dry-run",
                stdout=output,
                stderr=output,
            )
        except SystemExit as exc:  # ``--check`` signals pending work with exit code 1
            self.fail(f"pending migration for knowledge_inputs:\n{output.getvalue()}\n{exc}")

    def test_the_migration_lists_exactly_this_apps_tenant_tables(self):
        migration = import_module("knowledge_inputs.migrations.0001_initial")

        self.assertEqual(
            set(migration.TENANT_TABLES),
            {
                KnowledgeInputBinding._meta.db_table,
                KnowledgeOutputBinding._meta.db_table,
                KnowledgeInputEvent._meta.db_table,
            },
        )

    def test_every_organization_scoped_model_is_policied(self):
        """A new tenant table must not arrive without its policy."""

        migration = import_module("knowledge_inputs.migrations.0001_initial")
        policied = set(migration.TENANT_TABLES)
        tenant_tables = {
            model._meta.db_table
            for model in (KnowledgeInputBinding, KnowledgeOutputBinding, KnowledgeInputEvent)
            if any(field.name == "organization" for field in model._meta.local_fields)
        }

        self.assertEqual(tenant_tables - policied, set())

    def test_the_policy_sql_is_the_one_tenancy_installed_on_its_own_tables(self):
        # ``tenancy``'s migration COPIES its predicate so an already-migrated database
        # cannot diverge. This app generates from ``tenancy.rls`` instead, which is
        # safe only while the two agree -- so the agreement is asserted here.
        tenancy_migration = import_module("tenancy.migrations.0001_enable_organization_rls")
        table = KnowledgeInputBinding._meta.db_table

        enable = build_enable_rls_sql(table)

        self.assertIn(tenancy_migration.POLICY_USING, enable)
        self.assertIn(f'CREATE POLICY "{rls_policy_name(table)}"', enable)
        self.assertIn("ENABLE ROW LEVEL SECURITY", enable)
        # The disable path is the exact inverse, so a rollback of this app's
        # migration leaves no policy behind.
        disable = build_disable_rls_sql(table)
        self.assertIn(f'DROP POLICY IF EXISTS "{rls_policy_name(table)}"', disable)
        self.assertIn("DISABLE ROW LEVEL SECURITY", disable)
