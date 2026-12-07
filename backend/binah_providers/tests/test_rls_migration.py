"""The tenancy policy this app's migration installs must match the build's.

The predicate is copied into the migration on purpose (a historical migration
must not change because a module changed). These tests are what keep the copy
honest and keep the table list equal to the app's own organization-scoped models.
"""

from __future__ import annotations

import importlib

from django.apps import apps
from django.test import SimpleTestCase

MIGRATION_MODULE = "binah_providers.migrations.0002_enable_tenant_rls"


def _migration():
    return importlib.import_module(MIGRATION_MODULE)


class TenantTableListTest(SimpleTestCase):
    def test_the_migration_names_every_organization_scoped_model(self):
        declared = {
            model._meta.db_table
            for model in apps.get_app_config("binah_providers").get_models()
            if any(field.name == "organization_id" for field in model._meta.fields)
        }
        self.assertEqual(set(_migration().TENANT_TABLES), declared)

    def test_every_named_table_exists_in_this_app(self):
        tables = {
            model._meta.db_table
            for model in apps.get_app_config("binah_providers").get_models()
        }
        self.assertTrue(set(_migration().TENANT_TABLES) <= tables)


class PolicyTextTest(SimpleTestCase):
    def test_the_predicate_matches_the_tenancy_app(self):
        try:
            rls = importlib.import_module("tenancy.rls")
        except Exception:  # noqa: BLE001 - tenancy is another app; absent is fine
            self.skipTest("the tenancy app is not installed in this checkout")
        self.assertEqual(_migration().POLICY_USING, rls.RLS_POLICY_USING)
        self.assertEqual(_migration().POLICY_SUFFIX, rls.RLS_POLICY_SUFFIX)

    def test_the_generated_sql_enables_and_scopes_each_table(self):
        migration = _migration()
        for table in migration.TENANT_TABLES:
            sql = migration._enable_sql(table)
            self.assertIn(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY;', sql)
            self.assertIn(migration.POLICY_USING, sql)
            self.assertIn(f'DROP POLICY IF EXISTS "{table}_tenant_isolation"', sql)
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
