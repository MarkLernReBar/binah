"""The tenant bind this app reads and writes under.

Everything here is asserted against the CONNECTION, never against the ambient
contextvar: ``tenancy.rls.organization_bind_is_live`` /
``organization_bind_value`` read the bind record the single GUC writer publishes,
so a passing assertion means the database scope was actually established and
actually released.

The RLS policy in this tree is advisory (an unbound read is not emptied), so
these tests deliberately do not try to prove isolation by row visibility -- that
would need a non-owner role and a strict policy, neither of which exists yet.
What they pin is the bind lifecycle: established inside, restored (not merely
cleared) on exit, refused on a conflicting scope, and passed through when the
caller already holds it.
"""

from __future__ import annotations

import pytest
from django.db import connections, transaction

from context_profiles.tenant_scope import (
    TenantScopeError,
    bound_organization_leg,
    tenant_database_unit_if_unbound,
)
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import (
    get_current_organization_id,
    organization_scope,
    set_current_organization_id,
)
from tenancy.rls import (
    bind_organization_session,
    organization_bind_is_live,
    organization_bind_value,
)


def _alias() -> str:
    return current_tenant_db_alias()


def _bound() -> str | None:
    return organization_bind_value(connections[_alias()])


@pytest.fixture(autouse=True)
def _no_ambient_organization():
    """Every test starts and ends with no ambient organization.

    The middleware owns the contextvar's lifetime on a request path; a worker or
    command path has none. Leaving a value behind would make the next test's
    passthrough leg pass for the wrong reason.
    """

    set_current_organization_id(None)
    yield
    set_current_organization_id(None)


@pytest.mark.django_db
def test_the_read_leg_binds_for_its_body_and_releases_on_exit(organization):
    assert _bound() is None

    with bound_organization_leg(organization) as alias:
        assert alias == _alias()
        assert organization_bind_is_live(connections[alias])
        assert _bound() == str(organization.pk)

    assert _bound() is None


@pytest.mark.django_db
def test_the_read_leg_passes_through_a_caller_bind_and_leaves_it_live(organization):
    """A caller that already owns the bind keeps it after the leg.

    This is the request path: ``TenantContextMiddleware`` opened the scope, the
    leg must not open a second one or release the caller's.
    """

    with transaction.atomic(using=_alias()):
        assert bind_organization_session(str(organization.pk), using=_alias())
        with bound_organization_leg(organization):
            assert _bound() == str(organization.pk)
        assert _bound() == str(organization.pk)


@pytest.mark.django_db
def test_the_read_leg_refuses_another_organizations_live_bind(organization, organization_two):
    with transaction.atomic(using=_alias()):
        assert bind_organization_session(str(organization_two.pk), using=_alias())

        with pytest.raises(TenantScopeError, match="different organization"):
            with bound_organization_leg(organization):
                pytest.fail("a refused leg must not run its body")

        # Fail closed, and leave the caller's bind exactly as it was.
        assert _bound() == str(organization_two.pk)


@pytest.mark.parametrize("missing", [None, ""])
def test_the_read_leg_refuses_a_missing_organization(missing):
    """A missing organization must never become an empty ``app.org_id``.

    An empty GUC is indistinguishable from an unbind, so a leg that accepted one
    would report a scope it does not have.
    """

    with pytest.raises(TenantScopeError, match="not persisted"):
        with bound_organization_leg(missing):
            pytest.fail("a refused leg must not run its body")


@pytest.mark.django_db
def test_the_write_unit_binds_and_restores_the_connection_on_exit(organization):
    assert _bound() is None

    with tenant_database_unit_if_unbound(organization.pk, using=_alias()) as using:
        assert using == _alias()
        assert _bound() == str(organization.pk)

    assert _bound() is None
    assert get_current_organization_id() is None


@pytest.mark.django_db
def test_the_write_unit_passes_through_a_matching_live_bind(organization):
    with transaction.atomic(using=_alias()):
        assert bind_organization_session(str(organization.pk), using=_alias())

        with tenant_database_unit_if_unbound(organization.pk, using=_alias()):
            assert _bound() == str(organization.pk)

        assert _bound() == str(organization.pk)


@pytest.mark.django_db
def test_the_write_unit_refuses_a_conflicting_ambient_organization(organization, organization_two):
    with organization_scope(organization_id=organization_two.pk):
        with pytest.raises(TenantScopeError, match="another organization"):
            with tenant_database_unit_if_unbound(organization.pk, using=_alias()):
                pytest.fail("a refused unit must not run its body")

    assert _bound() is None


@pytest.mark.django_db
def test_the_write_unit_refuses_another_organizations_live_bind(organization, organization_two):
    with transaction.atomic(using=_alias()):
        assert bind_organization_session(str(organization_two.pk), using=_alias())

        with pytest.raises(TenantScopeError, match="another organization"):
            with tenant_database_unit_if_unbound(organization.pk, using=_alias()):
                pytest.fail("a refused unit must not run its body")


@pytest.mark.django_db
def test_the_write_unit_sets_the_ambient_organization_for_its_body_and_restores_it(organization):
    """A caller with no ambient organization gets one for the body only."""

    with tenant_database_unit_if_unbound(organization.pk, using=_alias()):
        assert get_current_organization_id() == str(organization.pk)

    assert get_current_organization_id() is None


def test_the_write_unit_refuses_a_non_uuid_organization_id():
    with pytest.raises(TenantScopeError, match="must be a UUID"):
        with tenant_database_unit_if_unbound("not-a-uuid", using=_alias()):
            pytest.fail("a refused unit must not run its body")
