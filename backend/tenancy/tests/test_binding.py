"""The residency API of ``tenancy.connection_manager``, proven on its own terms.

Every arm here answers a question a caller actually asks: which alias must my
statement use, does this organization have a database here, and does a bind that
names a database this process does not have fail loudly instead of silently
landing on the shared one.
"""

from __future__ import annotations

from django.db import DEFAULT_DB_ALIAS
from django.test import SimpleTestCase, TestCase, override_settings

from tenancy.connection_manager import (
    BoundTenantDatabase,
    TenantConnectionError,
    alias_connection_fingerprint,
    bind_tenant_database,
    current_tenant_db_alias,
    current_tenant_db_binding,
    registered_tenant_aliases,
    resolve_tenant_db_binding,
)
from tenancy.tiers import TenantTier
from users.tests.factories import make_organization


class AliasAccessorTests(SimpleTestCase):
    def test_unbound_accessor_answers_the_default_alias(self):
        self.assertEqual(current_tenant_db_alias(), DEFAULT_DB_ALIAS)
        self.assertIsNone(current_tenant_db_binding())

    def test_no_tenant_alias_is_registered(self):
        # Registering one is the per-tenant routing feature this build does not
        # have; an empty set is the truthful answer, not a placeholder.
        self.assertEqual(registered_tenant_aliases(), frozenset())

    def test_bind_publishes_the_token_and_restores_it(self):
        with bind_tenant_database(tier=TenantTier.SHARED) as alias:
            self.assertEqual(alias, DEFAULT_DB_ALIAS)
            self.assertEqual(
                current_tenant_db_binding(), BoundTenantDatabase(tier=TenantTier.SHARED)
            )
        self.assertIsNone(current_tenant_db_binding())

    def test_a_non_uuid_organization_records_nothing_rather_than_raising(self):
        with bind_tenant_database(tier=TenantTier.SHARED, organization_id="not-a-uuid"):
            self.assertIsNone(current_tenant_db_binding().organization_id)

    def test_a_named_alias_this_process_does_not_have_is_refused(self):
        with self.assertRaises(TenantConnectionError):
            with bind_tenant_database(tier=TenantTier.DEDICATED, alias="tenant_missing"):
                self.fail("the block must not be entered")

    def test_a_tier_that_is_not_a_tier_is_refused(self):
        with self.assertRaises(TenantConnectionError):
            with bind_tenant_database(tier="shared"):  # type: ignore[arg-type]
                self.fail("the block must not be entered")

    def test_a_nested_bind_restores_the_enclosing_one(self):
        with bind_tenant_database(tier=TenantTier.SHARED, organization_id=None):
            outer = current_tenant_db_binding()
            with bind_tenant_database(tier=TenantTier.SHARED):
                pass
            self.assertEqual(current_tenant_db_binding(), outer)
        self.assertIsNone(current_tenant_db_binding())

    def test_fingerprint_is_a_digest_of_the_registered_config(self):
        fingerprint = alias_connection_fingerprint(DEFAULT_DB_ALIAS)
        self.assertIsNotNone(fingerprint)
        self.assertEqual(len(fingerprint), 64)
        # Stable for the same config, absent for an alias that does not exist.
        self.assertEqual(fingerprint, alias_connection_fingerprint(DEFAULT_DB_ALIAS))
        self.assertIsNone(alias_connection_fingerprint("tenant_missing"))
        self.assertIsNone(alias_connection_fingerprint(""))


class ResolveBindingTests(TestCase):
    def test_bind_records_the_organization_without_changing_token_equality(self):
        organization = make_organization()
        with bind_tenant_database(
            tier=TenantTier.SHARED, organization_id=organization.id
        ):
            binding = current_tenant_db_binding()
            self.assertEqual(binding.organization_id, str(organization.id))
            # compare=False on the organization: two tokens for the same database
            # stay equal whatever organization they record.
            self.assertEqual(binding, BoundTenantDatabase(tier=TenantTier.SHARED))

    def test_a_known_organization_resolves_to_the_shared_tier(self):
        organization = make_organization()
        binding = resolve_tenant_db_binding(str(organization.id))
        self.assertEqual(binding, BoundTenantDatabase(tier=TenantTier.SHARED))
        self.assertEqual(binding.organization_id, str(organization.id))

    def test_an_unknown_organization_answers_none_rather_than_shared(self):
        # None is the callers' "not a tenant of this cell, refuse" leg. A shared
        # token here would let a caller proceed against a database that does not
        # hold the organization.
        self.assertIsNone(resolve_tenant_db_binding("00000000-0000-0000-0000-000000000000"))
        self.assertIsNone(resolve_tenant_db_binding(""))
        self.assertIsNone(resolve_tenant_db_binding(None))


@override_settings(TENANT_DB_ROUTING_ENABLED=True)
class FlagOnTests(SimpleTestCase):
    def test_the_flag_does_not_invent_a_tenant_alias(self):
        self.assertEqual(registered_tenant_aliases(), frozenset())
        self.assertEqual(current_tenant_db_alias(), DEFAULT_DB_ALIAS)
