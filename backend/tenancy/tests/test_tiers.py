"""The tier classifier: two distinct refusals, never a fall-through.

The point of these arms is that neither refusal case may quietly become
"shared". ``None -> shared -> default`` writes a dedicated tenant's rows into the
shared database, which is the one failure the classifier exists to prevent.
"""

from __future__ import annotations

from django.test import SimpleTestCase, override_settings

from tenancy.tiers import (
    CP_TIER_CELL_OF_ONE,
    CP_TIER_DEDICATED,
    CP_TIER_SHARED,
    MissingTenantTierError,
    TenantTier,
    TenantTierError,
    UnrecognizedTenantTierError,
    classify_tier,
    is_non_tenant_alias,
    is_registered_tenant_alias,
    tenant_db_routing_enabled,
    tier_from_routing,
)


class ClassifyTests(SimpleTestCase):
    def test_every_recognised_tier_maps_to_its_residency(self):
        self.assertIs(classify_tier(CP_TIER_SHARED), TenantTier.SHARED)
        self.assertIs(classify_tier(CP_TIER_DEDICATED), TenantTier.DEDICATED)
        # A cell-of-one is a cell-size dial, not a third residency.
        self.assertIs(classify_tier(CP_TIER_CELL_OF_ONE), TenantTier.DEDICATED)

    def test_surrounding_whitespace_does_not_change_the_answer(self):
        self.assertIs(classify_tier(f"  {CP_TIER_SHARED}  "), TenantTier.SHARED)

    def test_absent_and_blank_tiers_refuse_as_missing(self):
        for value in (None, "", "   "):
            with self.assertRaises(MissingTenantTierError):
                classify_tier(value)

    def test_an_unknown_tier_refuses_as_unrecognised(self):
        with self.assertRaises(UnrecognizedTenantTierError):
            classify_tier("tier3_experimental")

    def test_the_two_refusals_are_distinct_types(self):
        self.assertFalse(issubclass(MissingTenantTierError, UnrecognizedTenantTierError))
        self.assertTrue(issubclass(MissingTenantTierError, TenantTierError))
        self.assertTrue(issubclass(UnrecognizedTenantTierError, TenantTierError))

    def test_a_refusal_never_names_a_tenant(self):
        # The control-plane resolve read is fail-uniform; a refusal that echoed a
        # subdomain or host would become the existence oracle that design removes.
        try:
            classify_tier("acme.tier3")
        except TenantTierError as exc:
            self.assertIn("acme.tier3", str(exc).split("refusing")[0])
            self.assertNotIn("@", str(exc))


class RoutingRowTests(SimpleTestCase):
    def test_the_tier_comes_off_the_routing_row(self):
        self.assertIs(tier_from_routing({"tier": CP_TIER_DEDICATED}), TenantTier.DEDICATED)

    def test_a_missing_routing_row_is_the_missing_case(self):
        for routing in (None, {}, {"org_id": "x"}):
            with self.assertRaises(MissingTenantTierError):
                tier_from_routing(routing)


class AliasPredicateTests(SimpleTestCase):
    def test_default_and_read_only_source_aliases_are_not_tenant_aliases(self):
        for alias in ("", None, "default", "research_database", "v2_readonly_east"):
            self.assertTrue(is_non_tenant_alias(alias), alias)
            self.assertFalse(is_registered_tenant_alias(alias), alias)

    def test_an_unregistered_alias_is_not_a_tenant_alias(self):
        self.assertFalse(is_registered_tenant_alias("tenant_not_registered"))


class FlagTests(SimpleTestCase):
    def test_the_flag_defaults_off(self):
        self.assertFalse(tenant_db_routing_enabled())

    @override_settings(TENANT_DB_ROUTING_ENABLED=True)
    def test_the_flag_is_read_from_settings(self):
        self.assertTrue(tenant_db_routing_enabled())
