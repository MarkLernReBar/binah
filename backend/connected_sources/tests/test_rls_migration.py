"""The tenancy policy this app installs is the strict one, on exactly its tables."""

from __future__ import annotations

import importlib

from django.apps import apps
from django.test import SimpleTestCase

MIGRATION_MODULE = "connected_sources.migrations.0002_enable_tenant_rls"


def _migration():
    return importlib.import_module(MIGRATION_MODULE)


class TenantTableListTest(SimpleTestCase):
    def test_the_migration_names_every_organization_scoped_model(self):
        declared = {
            model._meta.db_table
            for model in apps.get_app_config("connected_sources").get_models()
            if any(field.attname == "organization_id" for field in model._meta.fields)
        }
        self.assertEqual(set(_migration().TENANT_TABLES), declared)

    def test_every_named_table_exists_in_this_app(self):
        tables = {
            model._meta.db_table
            for model in apps.get_app_config("connected_sources").get_models()
        }
        self.assertTrue(set(_migration().TENANT_TABLES) <= tables)


class PolicyTextTest(SimpleTestCase):
    def test_the_predicate_is_the_strict_one(self):
        predicate = _migration().POLICY_USING
        # Strict: an unbound connection matches nothing. The advisory predicate
        # used by tables that must be readable before sign-in would add
        # ``OR current_setting(...) IS NULL``; this surface must not.
        self.assertNotIn("IS NULL", predicate)
        self.assertEqual(
            predicate, "organization_id::text = current_setting('app.org_id', true)"
        )

    def test_the_generated_sql_forces_the_policy_on_each_table(self):
        migration = _migration()
        for table in migration.TENANT_TABLES:
            sql = migration._enable_sql(table)
            self.assertIn(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY;', sql)
            self.assertIn(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY;', sql)
            self.assertIn(migration.POLICY_USING, sql)
            self.assertIn("WITH CHECK", sql)
            self.assertIn(
                f'DROP POLICY IF EXISTS "{table}_tenant_isolation"', sql
            )
            self.assertIn("DISABLE ROW LEVEL SECURITY", migration._disable_sql(table))

    def test_the_migration_is_a_no_op_off_postgresql(self):
        class FakeEditor:
            class connection:
                vendor = "sqlite"

        called: list[str] = []

        class FakeCursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql):
                called.append(sql)

        FakeEditor.connection.cursor = lambda _self: FakeCursor()  # type: ignore[attr-defined]
        _migration().apply_forward(apps, FakeEditor())
        self.assertEqual(called, [])
