"""Seed and resolve default commercial catalog."""

from __future__ import annotations

from licensing.compiler import compile_entitlement_snapshot
from licensing.constants import DEFAULT_PLAN_SLUG
from licensing.generated_module_catalog import generated_feature_rows
from licensing.models import (
    Feature,
    OrganizationSubscription,
    Plan,
    PlanVersion,
    PlanVersionFeature,
)


def _nav_and_capability_features() -> list[tuple[str, str, str | None, bool, int | None]]:
    """(key, name, meter_key, enabled, monthly_limit) for this product's catalog.

    AN ENTITLEMENT KEY THAT NOTHING CHECKS IS A LICENCE TO SELL NOTHING. The
    source tree's catalog enumerated every navigable surface and every provider
    capability it sold -- email sends, video renders, lanes, research
    campaigns, CRM sync. The binah catalog covers the knowledge surface and the
    platform that governs it, so the catalog declares exactly what this code
    gates:

    * ``human_review_queue`` -- the entitlement Organization Knowledge's two
      capability writes declare in the Command Center registry;
    * ``approval_queue`` -- the entitlement the control plane's mandate and
      episodic-approval capabilities declare.

    NAVIGATION ENTITLEMENTS ARE ABSENT ON PURPOSE. The source published a
    ``nav_*`` row per screen and the shell gated on it. The frontend in this
    repository is being built against a smaller surface, and a nav entitlement
    invented here would grant a screen that does not exist (or, worse, be the
    only thing standing between a tenant and a screen that does). They are added
    in the same change that adds the screen.

    No meter is declared, because no capability in this build is metered: both
    knowledge writes are ``local_write`` with no ``quota_meter_key``. A meter
    row with no writer would make every usage report read zero.
    """
    caps = [
        ("human_review_queue", "Human review queue", None, True, None),
        ("approval_queue", "Approval queue", None, True, None),
    ]
    nav: list[tuple[str, str, str | None, bool, int | None]] = []
    caps_rows = caps
    rows: list[tuple[str, str, str | None, bool, int | None]] = []
    for key, name, meter, enabled, limit in nav:
        rows.append((key, name, meter, enabled, limit))
    for key, name, meter, enabled, limit in caps_rows:
        rows.append((key, name, meter, enabled, limit))
    rows.extend(generated_feature_rows())
    entitlement_counts: dict[str, int] = {}
    meter_counts: dict[str, int] = {}
    for key, _name, meter, _enabled, _limit in rows:
        entitlement_counts[key] = entitlement_counts.get(key, 0) + 1
        if meter:
            meter_counts[meter] = meter_counts.get(meter, 0) + 1
    duplicate_entitlements = sorted(key for key, count in entitlement_counts.items() if count > 1)
    if duplicate_entitlements:
        raise ValueError("duplicate entitlement mappings: " + ", ".join(duplicate_entitlements))
    duplicate_meters = sorted(key for key, count in meter_counts.items() if count > 1)
    if duplicate_meters:
        raise ValueError("duplicate meter mappings: " + ", ".join(duplicate_meters))
    return rows


def seed_licensing_catalog() -> PlanVersion:
    """Create or refresh the default standard plan catalog."""
    plan, _ = Plan.objects.get_or_create(
        slug=DEFAULT_PLAN_SLUG,
        defaults={"name": "Standard", "is_active": True},
    )
    plan_version, _ = PlanVersion.objects.get_or_create(
        plan=plan,
        version=1,
        defaults={"label": "Standard v1", "is_published": True},
    )
    for key, name, meter_key, enabled, monthly_limit in _nav_and_capability_features():
        feature, _ = Feature.objects.get_or_create(
            key=key,
            defaults={"name": name, "meter_key": meter_key or ""},
        )
        if meter_key and not feature.meter_key:
            feature.meter_key = meter_key
            feature.save(update_fields=["meter_key", "updated_at"])
        PlanVersionFeature.objects.update_or_create(
            plan_version=plan_version,
            feature=feature,
            defaults={"enabled": enabled, "monthly_limit": monthly_limit},
        )
    return plan_version


def get_default_plan_version() -> PlanVersion:
    version = (
        PlanVersion.objects.filter(plan__slug=DEFAULT_PLAN_SLUG, is_published=True)
        .order_by("-version")
        .first()
    )
    if version is None:
        version = seed_licensing_catalog()
    return version


def ensure_default_subscription(organization) -> OrganizationSubscription:
    """Give ``organization`` the default plan, compiling its entitlement snapshot.

    UNDER A TENANT BIND, because the subscription row is organization-scoped: an
    unbound ``get_or_create`` through the scoped manager sees no row, inserts one,
    and collides with the row it could not see on
    ``licensing_organizationsubscription_organization_id_key``. The bind is the
    repair, and it is the same binder every other read in this app uses.
    """

    from licensing.org_binding import _bind_task_organization_guc

    with _bind_task_organization_guc(getattr(organization, "id", organization)):
        plan_version = get_default_plan_version()
        subscription, created = OrganizationSubscription.objects.get_or_create(
            organization=organization,
            defaults={
                "plan_version": plan_version,
                "status": OrganizationSubscription.Status.ACTIVE,
            },
        )
        if not created and subscription.plan_version_id != plan_version.id:
            subscription.plan_version = plan_version
            subscription.save(update_fields=["plan_version", "updated_at"])
        compile_entitlement_snapshot(organization, plan_version=subscription.plan_version)
        return subscription
