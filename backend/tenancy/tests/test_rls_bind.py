"""The RLS primitives, proven against PostgreSQL.

Every arm that asserts an isolation outcome is ``skipUnless`` the connection is
PostgreSQL AND is run as a non-owner probe role, because the default test
connection is the table owner and would make the assertion vacuous. The arms that
need no database (the predicate contract, the exempt-path predicate) always run.
"""

from unittest import skipUnless

from django.db import DEFAULT_DB_ALIAS, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings

from tenancy import rls
from tenancy.context import clear_current_organization
from tenancy.tests.support import non_owner_role
from users.access_roles import OrganizationBindError, organization_bound
from users.tests.factories import make_member

IS_POSTGRES = connection.vendor == "postgresql"


class PredicateStringTests(TestCase):
    def test_the_advisory_predicate_is_the_one_shipped(self):
        # The migration carries a COPY of the predicate on purpose (a historical
        # migration that read a mutable module could emit a different policy on a
        # fresh database than every migrated one holds). This asserts the copy
        # cannot drift silently.
        from importlib import import_module

        migration = import_module("tenancy.migrations.0001_enable_organization_rls")
        self.assertEqual(migration.POLICY_USING, rls.RLS_POLICY_USING)
        self.assertEqual(migration.TENANT_TABLES, ("users_userprofile", "users_membership"))

    def test_policy_name_is_the_suffix_contract(self):
        self.assertEqual(rls.rls_policy_name("users_userprofile"), "users_userprofile_tenant_isolation")

    def test_exempt_paths(self):
        self.assertTrue(rls.is_rls_txn_exempt_path("/api/v1/ai/stream/"))
        self.assertTrue(rls.is_rls_txn_exempt_path("/api/v1/videos/7/thumbnail/"))
        self.assertFalse(rls.is_rls_txn_exempt_path("/api/v1/auth/profiles/"))
        self.assertFalse(rls.is_rls_txn_exempt_path("/api/v1/auth/profiles.json/"))
        self.assertFalse(rls.is_rls_txn_exempt_path("/"))


@skipUnless(IS_POSTGRES, "the app.org_id write is a PostgreSQL primitive")
class BindLivenessTests(TestCase):
    """The record must never outlive the transaction that made it."""

    def setUp(self):
        clear_current_organization()
        self.organization, self.user, self.profile, self.membership = make_member()

    @override_settings(TENANT_RLS_ENABLED=False)
    def test_bind_is_a_no_op_with_the_flag_off(self):
        with transaction.atomic():
            self.assertTrue(
                rls.bind_organization_session(str(self.organization.id), using=DEFAULT_DB_ALIAS)
            )
            self.assertFalse(rls.organization_bind_is_live(connections[DEFAULT_DB_ALIAS]))

    @override_settings(TENANT_RLS_ENABLED=True)
    def test_bind_publishes_a_live_record_inside_the_transaction(self):
        using = DEFAULT_DB_ALIAS
        with transaction.atomic(using=using):
            self.assertTrue(
                rls.bind_organization_session(str(self.organization.id), using=using)
            )
            connection = connections[using]
            self.assertTrue(rls.organization_bind_is_live(connection))
            self.assertEqual(
                rls.organization_bind_value(connection), str(self.organization.id)
            )
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_setting('app.org_id', true)")
                self.assertEqual(cursor.fetchone()[0], str(self.organization.id))

    @override_settings(TENANT_RLS_ENABLED=True)
    def test_record_is_gone_after_the_transaction_ends(self):
        using = DEFAULT_DB_ALIAS
        connection = connections[using]
        with transaction.atomic(using=using):
            rls.bind_organization_session(str(self.organization.id), using=using)
            self.assertTrue(rls.organization_bind_is_live(connection))
        self.assertFalse(rls.organization_bind_is_live(connection))
        self.assertIsNone(rls.organization_bind_value(connection))

    @override_settings(TENANT_RLS_ENABLED=True)
    def test_an_empty_bind_is_not_a_bind(self):
        using = DEFAULT_DB_ALIAS
        with transaction.atomic(using=using):
            rls.bind_organization_session(str(self.organization.id), using=using)
            rls.bind_organization_session("", using=using)
            connection = connections[using]
            self.assertFalse(rls.organization_bind_is_live(connection))
            self.assertIsNone(rls.organization_bind_value(connection))

    @override_settings(TENANT_RLS_ENABLED=True)
    def test_organization_bound_restores_the_enclosing_bind(self):
        using = DEFAULT_DB_ALIAS
        connection = connections[using]
        outer_org = self.organization
        with transaction.atomic(using=using):
            rls.bind_organization_session(str(outer_org.id), using=using)
            with organization_bound(str(self.membership.organization_id)):
                self.assertEqual(rls.organization_bind_value(connection), str(outer_org.id))
            # The enclosing bind survives the inner unit's exit. Without the
            # restore it would have been blanked for the rest of the transaction,
            # which is a cross-tenant read rather than a lost bind.
            self.assertEqual(rls.organization_bind_value(connection), str(outer_org.id))

    def test_organization_bound_refuses_a_missing_organization(self):
        with self.assertRaises(OrganizationBindError):
            with organization_bound(None):
                pass
        with self.assertRaises(OrganizationBindError):
            with organization_bound(""):
                pass


@skipUnless(IS_POSTGRES, "the policy catalog is PostgreSQL-only")
class PolicyPresenceTests(TestCase):
    """The migration actually installed the policy on both tenant tables."""

    def test_policies_exist_and_are_advisory(self):
        with connection.cursor() as cursor:
            for table in ("users_userprofile", "users_membership"):
                cursor.execute(
                    "SELECT qual FROM pg_policies WHERE tablename = %s AND policyname = %s",
                    [table, rls.rls_policy_name(table)],
                )
                row = cursor.fetchone()
                self.assertIsNotNone(row, f"no policy on {table}")
                # The advisory shape: an unbound GUC admits every row. If this
                # ever becomes fail-closed, the login path must change in the
                # same commit -- which is why the posture is asserted, not noted.
                self.assertIn("IS NULL", row[0])
                self.assertIn("app.org_id", row[0])

    def test_row_level_security_is_enabled(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT relname, relrowsecurity FROM pg_class "
                "WHERE relname IN ('users_userprofile', 'users_membership')"
            )
            observed = dict(cursor.fetchall())
        self.assertEqual(observed.get("users_userprofile"), True)
        self.assertEqual(observed.get("users_membership"), True)


@skipUnless(IS_POSTGRES, "row-level security is PostgreSQL-only")
@override_settings(TENANT_RLS_ENABLED=True)
class TenantIsolationTests(TransactionTestCase):
    """Runs as a NON-OWNER role: the only way a policy assertion is real."""

    def setUp(self):
        clear_current_organization()
        self.org_a, self.user_a, self.profile_a, self.membership_a = make_member(
            email="a@example.test"
        )
        self.org_b, self.user_b, self.profile_b, self.membership_b = make_member(
            email="b@example.test"
        )

    def tearDown(self):
        clear_current_organization()

    def _visible_profile_ids(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT id FROM users_userprofile")
            return {str(row[0]) for row in cursor.fetchall()}

    def test_bound_role_sees_only_its_organization(self):
        with transaction.atomic():
            self.assertTrue(
                rls.bind_organization_session(str(self.org_a.id), using=DEFAULT_DB_ALIAS)
            )
            with non_owner_role(
                role="binah_rls_probe_a",
                grants=[("SELECT", "users_userprofile"), ("SELECT", "users_membership")],
            ):
                self.assertEqual(self._visible_profile_ids(), {str(self.profile_a.id)})

    def test_unbound_role_sees_every_row_under_the_advisory_policy(self):
        with non_owner_role(
            role="binah_rls_probe_unbound",
            grants=[("SELECT", "users_userprofile")],
        ):
            self.assertEqual(
                self._visible_profile_ids(),
                {str(self.profile_a.id), str(self.profile_b.id)},
            )

    def test_binding_the_other_organization_hides_the_first(self):
        with transaction.atomic():
            rls.bind_organization_session(str(self.org_b.id), using=DEFAULT_DB_ALIAS)
            with non_owner_role(
                role="binah_rls_probe_b",
                grants=[("SELECT", "users_userprofile")],
            ):
                self.assertEqual(self._visible_profile_ids(), {str(self.profile_b.id)})


@skipUnless(IS_POSTGRES, "the short database unit writes the PostgreSQL GUC")
@override_settings(TENANT_RLS_ENABLED=True)
class TenantDatabaseUnitTests(TestCase):
    """The short unit is what streaming, worker and command paths use."""

    def setUp(self):
        clear_current_organization()
        self.organization, self.user, self.profile, self.membership = make_member()

    def tearDown(self):
        clear_current_organization()

    def test_unit_binds_inside_its_transaction_and_clears_on_exit(self):
        from tenancy.context import get_current_organization_id

        with rls.tenant_database_unit(self.organization.id, using=DEFAULT_DB_ALIAS) as org_id:
            self.assertEqual(str(org_id), str(self.organization.id))
            self.assertEqual(get_current_organization_id(), str(self.organization.id))
            self.assertTrue(
                rls.organization_bind_is_live(connections[DEFAULT_DB_ALIAS])
            )
        self.assertIsNone(get_current_organization_id())
        self.assertFalse(rls.organization_bind_is_live(connections[DEFAULT_DB_ALIAS]))

    def test_unit_refuses_a_conflicting_ambient_organization(self):
        from tenancy.context import set_current_organization_id

        foreign = make_member()[0]
        set_current_organization_id(foreign.id)
        try:
            with self.assertRaises(rls.TenantDatabaseUnitError):
                with rls.tenant_database_unit(self.organization.id, using=DEFAULT_DB_ALIAS):
                    pass
        finally:
            clear_current_organization()

    def test_unit_refuses_a_non_uuid(self):
        with self.assertRaises(rls.TenantDatabaseUnitError):
            with rls.tenant_database_unit("not-a-uuid", using=DEFAULT_DB_ALIAS):
                pass

    def test_unit_refuses_an_unconfigured_alias(self):
        with self.assertRaises(rls.TenantDatabaseUnitError):
            with rls.tenant_database_unit(self.organization.id, using="nope"):
                pass

    def test_if_unbound_passes_through_a_matching_live_bind(self):
        using = DEFAULT_DB_ALIAS
        connection = connections[using]
        with transaction.atomic(using=using):
            rls.bind_organization_session(str(self.organization.id), using=using)
            with rls.tenant_database_unit_if_unbound(self.organization.id, using=using):
                # The caller's bind is intact, and the passthrough leg did not
                # blank it on exit -- which is the whole point of this helper.
                self.assertEqual(
                    rls.organization_bind_value(connection), str(self.organization.id)
                )
            self.assertEqual(
                rls.organization_bind_value(connection), str(self.organization.id)
            )

    def test_if_unbound_refuses_a_bind_naming_another_organization(self):
        using = DEFAULT_DB_ALIAS
        foreign = make_member()[0]
        with transaction.atomic(using=using):
            rls.bind_organization_session(str(foreign.id), using=using)
            with self.assertRaises(rls.TenantDatabaseUnitError):
                with rls.tenant_database_unit_if_unbound(self.organization.id, using=using):
                    pass

    def test_if_unbound_opens_a_unit_when_nothing_is_bound(self):
        from tenancy.context import get_current_organization_id

        with rls.tenant_database_unit_if_unbound(self.organization.id, using=DEFAULT_DB_ALIAS):
            self.assertEqual(get_current_organization_id(), str(self.organization.id))
        self.assertIsNone(get_current_organization_id())

    @override_settings(TENANT_RLS_ENABLED=False)
    def test_migration_bind_ignores_the_runtime_flag(self):
        using = DEFAULT_DB_ALIAS
        with transaction.atomic(using=using):
            self.assertTrue(
                rls.bind_organization_migration_session(self.organization.id, using=using)
            )
            self.assertEqual(
                rls.organization_bind_value(connections[using]), str(self.organization.id)
            )

    def test_announce_publishes_and_none_clears(self):
        using = DEFAULT_DB_ALIAS
        connection = connections[using]
        with transaction.atomic(using=using):
            rls.announce_organization_bind(
                connection=connection, value=str(self.organization.id)
            )
            self.assertEqual(rls.organization_bind_value(connection), str(self.organization.id))
            rls.announce_organization_bind(connection=connection, value=None)
            self.assertFalse(rls.organization_bind_is_live(connection))
