"""The tenant leg: one bind, no wrong-tenant read, and it puts things back.

These are the properties the whole product's isolation rests on, and each one is
a case a caller can actually reach:

* a unit binds ``app.org_id`` on the connection for its transaction and clears it
  on exit, so a later statement does not inherit the scope;
* an organization that is not a UUID, or is missing, is REFUSED rather than
  written as an empty bind -- an empty bind reads as "unbound", not as "this
  tenant";
* a connection already bound to ANOTHER organization refuses, and does not
  rebind;
* a passthrough unit binds nothing when the connection is already correctly
  bound, because a second bind's exit would clear the first one's scope;
* ``announce_organization_bind`` records a raw writer's bind without issuing a
  GUC write of its own, which is what lets the org-read tripwire see the worker's
  conditional CTE binds.
"""

from __future__ import annotations

import uuid

import pytest
from django.db import connection, transaction

from task_outbox.tenant_units import (
    TenantDatabaseBindFailed,
    TenantDatabaseUnitError,
    announce_organization_bind,
    bound_organization_leg,
    tenant_database_unit,
    tenant_database_unit_if_unbound,
)
from tenancy.rls import (
    bind_organization_session,
    clear_organization_bind_record,
    clear_organization_session,
    organization_bind_is_live,
    organization_bind_value,
)
from users.models import Organization

pytestmark = pytest.mark.django_db(transaction=True)


def _organization() -> Organization:
    return Organization.objects.create(
        name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}"
    )


def _current_guc() -> str:
    with connection.cursor() as cursor:
        cursor.execute("SELECT COALESCE(current_setting('app.org_id', true), '')")
        return cursor.fetchone()[0]


def test_unit_binds_and_clears_the_guc() -> None:
    organization = _organization()

    with tenant_database_unit(organization.id, using=connection.alias) as bound:
        assert bound == organization.id
        assert _current_guc() == str(organization.id)
        assert organization_bind_value(connection) == str(organization.id)

    assert _current_guc() == ""
    assert organization_bind_is_live(connection) is False


def test_unit_refuses_a_malformed_organization() -> None:
    with pytest.raises(TenantDatabaseUnitError):
        with tenant_database_unit("not-a-uuid", using=connection.alias):
            pass


def test_unit_refuses_a_missing_organization() -> None:
    """A missing organization must never be written as an empty bind."""

    with pytest.raises(TenantDatabaseUnitError):
        with tenant_database_unit("", using=connection.alias):
            pass


def test_unit_refuses_an_unconfigured_alias() -> None:
    with pytest.raises(TenantDatabaseUnitError):
        with tenant_database_unit(uuid.uuid4(), using="not-a-database"):
            pass


def test_passthrough_leg_passes_through_the_same_live_bind() -> None:
    """The passthrough must bind NOTHING: a second bind's exit would clear the first."""

    organization = _organization()

    with transaction.atomic():
        assert bind_organization_session(str(organization.id), using=connection.alias)
        with tenant_database_unit_if_unbound(organization.id, using=connection.alias):
            assert _current_guc() == str(organization.id)
        # The enclosing bind survives the passthrough: nothing cleared it.
        assert _current_guc() == str(organization.id)
        assert organization_bind_value(connection) == str(organization.id)


def test_passthrough_leg_opens_a_unit_when_the_connection_is_unbound() -> None:
    organization = _organization()

    with tenant_database_unit_if_unbound(organization.id, using=connection.alias) as bound:
        assert bound == organization.id
        assert _current_guc() == str(organization.id)


def test_passthrough_leg_refuses_a_different_organization_bind() -> None:
    organization = _organization()
    other = _organization()

    with transaction.atomic():
        assert bind_organization_session(str(organization.id), using=connection.alias)
        with pytest.raises(TenantDatabaseUnitError):
            with tenant_database_unit_if_unbound(other.id, using=connection.alias):
                pass
        assert _current_guc() == str(organization.id)


def test_bound_organization_leg_refuses_another_live_bind() -> None:
    organization = _organization()
    other = _organization()

    with transaction.atomic():
        assert bind_organization_session(str(organization.id), using=connection.alias)
        with pytest.raises(TenantDatabaseUnitError):
            with bound_organization_leg(other):
                pass
        # The refusal leaves the enclosing bind exactly as it was.
        assert _current_guc() == str(organization.id)


def test_bound_organization_leg_is_a_no_op_for_the_same_organization() -> None:
    organization = _organization()

    with transaction.atomic():
        assert bind_organization_session(str(organization.id), using=connection.alias)
        with bound_organization_leg(organization) as alias:
            assert alias == connection.alias
            assert _current_guc() == str(organization.id)
        assert _current_guc() == str(organization.id)


def test_bound_organization_leg_binds_inside_a_caller_owned_atomic() -> None:
    """An open atomic with no live bind: bind inside it, then clear on exit."""

    organization = _organization()

    with transaction.atomic():
        with bound_organization_leg(organization) as alias:
            assert alias == connection.alias
            assert _current_guc() == str(organization.id)
        # The leg clears the bind it added, because the transaction it runs in
        # belongs to the caller and a left-behind bind would scope its later
        # statements.
        assert _current_guc() == ""
        assert organization_bind_is_live(connection) is False


def test_bound_organization_leg_restores_the_previous_identity_when_asked() -> None:
    """The one governed crossing: bind, then put the caller's identity back."""

    organization = _organization()
    other = _organization()

    with transaction.atomic():
        assert bind_organization_session(str(other.id), using=connection.alias)
        with bound_organization_leg(organization, restore_previous_live_bind=True):
            assert _current_guc() == str(organization.id)
        assert _current_guc() == str(other.id)


def test_announce_records_a_raw_bind_without_writing_the_guc() -> None:
    organization = _organization()

    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('app.org_id', %s, true)", [str(organization.id)]
            )
        clear_organization_bind_record(connection)
        assert organization_bind_is_live(connection) is False

        announce_organization_bind(connection=connection, value=str(organization.id))

        assert organization_bind_is_live(connection) is True
        assert organization_bind_value(connection) == str(organization.id)


def test_announce_of_none_records_unbound() -> None:
    organization = _organization()

    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('app.org_id', %s, true)", [str(organization.id)]
            )
        announce_organization_bind(connection=connection, value=None)
        assert organization_bind_is_live(connection) is False
        assert organization_bind_value(connection) is None


def test_bind_failure_type_is_a_unit_error() -> None:
    """Every caller catches the unit error; the bind failure must be one."""

    assert issubclass(TenantDatabaseBindFailed, TenantDatabaseUnitError)
