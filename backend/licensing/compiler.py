"""Compile PlanVersion + subscription into EntitlementSnapshot.

THE COMPILE RUNS UNDER A TENANT BIND, AND THAT IS NOT DECORATION. Every row here
(``OrganizationSubscription``, ``EntitlementSnapshot``, the plan's feature rows)
is organization-scoped, so with ``TENANT_SCOPED_MANAGERS_ENABLED`` on:

* an UNBOUND read through ``objects`` returns ``.none()`` -- "no subscription"
  for a tenant that has one, which then takes the create path;
* an UNBOUND ``update_or_create`` through ``objects`` finds nothing and
  INSERTS, and the insert collides with the row it failed to see on
  ``licensing_entitlementsnapshot_organization_id_key``.

That collision is how this was found: a first subscription compile raised
``IntegrityError`` instead of writing the snapshot. The bind is the repair, and it
is the same binder the rest of this app's reads use, so there is still one way to
be scoped.
"""

from __future__ import annotations

from typing import Any

from licensing.models import EntitlementSnapshot, OrganizationSubscription, PlanVersion
from licensing.org_binding import _bind_task_organization_guc


def compile_entitlement_snapshot(
    organization,
    *,
    plan_version: PlanVersion | None = None,
) -> EntitlementSnapshot:
    with _bind_task_organization_guc(getattr(organization, "id", organization)):
        return _compile_bound(organization, plan_version=plan_version)


def _compile_bound(
    organization,
    *,
    plan_version: PlanVersion | None = None,
) -> EntitlementSnapshot:
    subscription = OrganizationSubscription.objects.filter(organization=organization).first()
    if plan_version is None:
        if subscription is None:
            from licensing.catalog import ensure_default_subscription

            subscription = ensure_default_subscription(organization)
        plan_version = subscription.plan_version

    features: dict[str, bool] = {}
    limits: dict[str, int] = {}
    sources: dict[str, str] = {}

    rows = plan_version.feature_rows.select_related("feature").all()
    for row in rows:
        key = row.feature.key
        features[key] = bool(row.enabled)
        sources[key] = "licensing_plan"
        if row.monthly_limit is not None:
            limits[key] = int(row.monthly_limit)

    snapshot, _ = EntitlementSnapshot.objects.update_or_create(
        organization=organization,
        defaults={
            "plan_version": plan_version,
            "features": features,
            "limits": limits,
            "sources": sources,
        },
    )
    return snapshot


def snapshot_payload(snapshot: EntitlementSnapshot) -> dict[str, Any]:
    return {
        "plan_slug": snapshot.plan_version.plan.slug,
        "plan_version": snapshot.plan_version.version,
        "features": dict(snapshot.features or {}),
        "limits": dict(snapshot.limits or {}),
        "sources": dict(snapshot.sources or {}),
        "compiled_at": snapshot.compiled_at.isoformat() if snapshot.compiled_at else None,
    }
