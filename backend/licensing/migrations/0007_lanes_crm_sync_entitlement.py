"""Turn on `lanes_crm_sync` (lanes with no sequence) for every organization on the default plan.

``seed_licensing_catalog`` runs only while no plan version exists, so the feature the catalog
now declares never reaches an environment seeded before it, and every entitlement check reads
the organization's compiled snapshot (the same delivery gap 0006 closed for
``lane_contract_admin``). This adds the feature, enabled, to every published version of the
default plan, and to any plan that already grants lanes (`refill_allocation` enabled) when it
has no row for it. A row a non-default plan already carries is never changed. The default
plan's row is set to enabled even when an earlier catalog seed already wrote it disabled,
because the product ruling is that every organization on the default plan holds it. Each
snapshot compiled from a touched version is brought up to date for this feature only.

Creating a lane with no feed stays admin-only; the entitlement is the second gate and the
Lanes drawer shows the choice only for an admin holding it.

Idempotent: a second run finds the rows and snapshot values in place and writes nothing.
A fresh database has no plan yet, so it is a no-op there and the catalog seed adds the
feature (enabled) when it first runs.

Snapshots sit under organization row security, so each is read and written with that
organization's ``app.org_id`` bound for the statement's transaction (Postgres only).
"""

from __future__ import annotations

from django.db import migrations
from django.db.models import Q

DEFAULT_PLAN_SLUG = "standard"
#: a plan that grants this already runs lanes
LANES_FEATURE = "refill_allocation"
FEATURE_KEY = "lanes_crm_sync"
FEATURE_NAME = "Lanes without a sequence (CRM sync)"


def _bind_org(schema_editor, organization_id) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT set_config('app.org_id', %s, true)", [str(organization_id)])


def deliver_lanes_crm_sync(apps, schema_editor):
    Feature = apps.get_model("licensing", "Feature")
    PlanVersion = apps.get_model("licensing", "PlanVersion")
    PlanVersionFeature = apps.get_model("licensing", "PlanVersionFeature")
    EntitlementSnapshot = apps.get_model("licensing", "EntitlementSnapshot")
    Organization = apps.get_model("users", "Organization")

    lanes_versions = PlanVersionFeature.objects.filter(
        feature__key=LANES_FEATURE, enabled=True
    ).values_list("plan_version_id", flat=True)
    versions = list(
        PlanVersion.objects.filter(is_published=True).filter(
            Q(plan__slug=DEFAULT_PLAN_SLUG) | Q(pk__in=list(lanes_versions))
        )
    )
    if not versions:
        return
    feature, _ = Feature.objects.get_or_create(key=FEATURE_KEY, defaults={"name": FEATURE_NAME})
    enabled_by_version: dict = {}
    for version in versions:
        if version.plan.slug == DEFAULT_PLAN_SLUG:
            row, _ = PlanVersionFeature.objects.update_or_create(
                plan_version=version, feature=feature, defaults={"enabled": True}
            )
        else:
            row, _ = PlanVersionFeature.objects.get_or_create(
                plan_version=version, feature=feature, defaults={"enabled": True}
            )
        enabled_by_version[version.pk] = bool(row.enabled)

    for organization_id in list(Organization.objects.values_list("pk", flat=True)):
        _bind_org(schema_editor, organization_id)
        snapshot = EntitlementSnapshot.objects.filter(organization_id=organization_id).first()
        if snapshot is None or snapshot.plan_version_id not in enabled_by_version:
            continue
        wanted = enabled_by_version[snapshot.plan_version_id]
        features = dict(snapshot.features or {})
        if features.get(FEATURE_KEY) == wanted:
            continue
        sources = dict(snapshot.sources or {})
        features[FEATURE_KEY] = wanted
        sources[FEATURE_KEY] = "licensing_plan"
        snapshot.features = features
        snapshot.sources = sources
        snapshot.save(update_fields=["features", "sources", "compiled_at"])
    _bind_org(schema_editor, "")


class Migration(migrations.Migration):
    dependencies = [
        ("licensing", "0006_lane_contract_admin_entitlement"),
    ]

    operations = [
        # forward only: turning an entitlement off again is a plan decision, not a rollback
        migrations.RunPython(deliver_lanes_crm_sync, migrations.RunPython.noop),
    ]
