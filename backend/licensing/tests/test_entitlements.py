"""The entitlement path: seed, compile, check, and refuse when not entitled.

The question this app answers is "may this tenant use this capability", and the
answer must come from durable rows rather than from a default in code:

* seeding the catalog creates the plan this product sells, and is idempotent;
* a subscription compiles a SNAPSHOT, so the answer is a stored value that a
  downgrade changes in one place;
* a key the plan carries answers True, a key it does not carry answers False --
  including every key from a surface this product does not ship, which is what
  keeps an ancient report from reading an absent feature as granted.
"""

from __future__ import annotations

import uuid

import pytest

from licensing.catalog import ensure_default_subscription, seed_licensing_catalog
from licensing.command_center_service import (
    command_center_entitlement_enabled,
    command_center_quota_remaining,
)
from licensing.models import EntitlementSnapshot, PlanVersion
from users.models import Organization

pytestmark = pytest.mark.django_db(transaction=True)


def _organization() -> Organization:
    return Organization.objects.create(name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")


def test_seeding_the_catalog_is_idempotent() -> None:
    first = seed_licensing_catalog()
    second = seed_licensing_catalog()

    assert isinstance(first, PlanVersion)
    assert first.pk == second.pk
    assert PlanVersion.objects.filter(plan__slug="standard").count() == 1


def test_subscription_compiles_a_snapshot_with_this_products_entitlements() -> None:
    organization = _organization()
    ensure_default_subscription(organization)

    snapshot = EntitlementSnapshot.all_objects.get(organization=organization)
    assert snapshot.features["human_review_queue"] is True
    assert snapshot.features["approval_queue"] is True
    # A key from a surface this product does not ship is ABSENT, not defaulted.
    assert "capability_email_send" not in snapshot.features


def test_entitlement_check_reads_the_snapshot() -> None:
    organization = _organization()
    ensure_default_subscription(organization)

    assert command_center_entitlement_enabled(organization, "human_review_queue") is True
    assert command_center_entitlement_enabled(organization, "capability_email_send") is False


def test_a_downgraded_snapshot_refuses_the_entitlement() -> None:
    organization = _organization()
    ensure_default_subscription(organization)
    snapshot = EntitlementSnapshot.all_objects.get(organization=organization)
    snapshot.features = {}
    snapshot.save(update_fields=["features", "updated_at"])

    assert command_center_entitlement_enabled(organization, "human_review_queue") is False


def test_an_unmetered_entitlement_has_no_quota_ceiling() -> None:
    """No meter means no ceiling -- and no invented number either."""

    organization = _organization()
    ensure_default_subscription(organization)

    assert command_center_quota_remaining(organization, "some_meter") is None
