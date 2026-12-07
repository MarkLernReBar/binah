"""Deliver catalog entitlements added after an environment was seeded (R5).

``seed_licensing_catalog`` runs only while no plan version exists, and every entitlement
check reads the organization's compiled snapshot, so a feature added to the catalog later
(``lane_contract_admin``, which every Lane Contract read and write needs) never reaches an
environment seeded before it. This adds each missing feature to every published version of
the default plan and of any plan that already grants lanes (`refill_allocation` enabled), never
changing a row a plan already has, and brings each snapshot compiled from such a version up to
date for those features only.

Idempotent: a second run finds the rows and the snapshot values in place and writes nothing.
A fresh database has no plan yet, so it is a no-op there and the catalog seed adds the
features when it first runs. A plan without lanes is left unchanged.

Snapshots sit under organization row security, so each is read and written with that
organization's ``app.org_id`` bound for the statement's transaction (Postgres only).
"""

from __future__ import annotations

from django.db import migrations
from django.db.models import Q

DEFAULT_PLAN_SLUG = "standard"
#: a plan that grants this already runs lanes, so it needs the contract that now drives them
LANES_FEATURE = "refill_allocation"
#: (key, name, enabled) as licensing/catalog.py declares them
ADDED_FEATURES = (("lane_contract_admin", "Lane contract administration", True),)


def _bind_org(schema_editor, organization_id) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT set_config('app.org_id', %s, true)", [str(organization_id)])


def deliver_added_features(apps, schema_editor):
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
    enabled_by_version: dict = {}
    for key, name, enabled in ADDED_FEATURES:
        feature, _ = Feature.objects.get_or_create(key=key, defaults={"name": name})
        for version in versions:
            row, _ = PlanVersionFeature.objects.get_or_create(
                plan_version=version, feature=feature, defaults={"enabled": enabled}
            )
            enabled_by_version.setdefault(version.pk, {})[key] = bool(row.enabled)

    for organization_id in list(Organization.objects.values_list("pk", flat=True)):
        _bind_org(schema_editor, organization_id)
        snapshot = EntitlementSnapshot.objects.filter(organization_id=organization_id).first()
        if snapshot is None or snapshot.plan_version_id not in enabled_by_version:
            continue
        features = dict(snapshot.features or {})
        sources = dict(snapshot.sources or {})
        wanted = enabled_by_version[snapshot.plan_version_id]
        if all(features.get(key) == value for key, value in wanted.items()):
            continue
        for key, value in wanted.items():
            features[key] = value
            sources[key] = "licensing_plan"
        snapshot.features = features
        snapshot.sources = sources
        snapshot.save(update_fields=["features", "sources", "compiled_at"])
    _bind_org(schema_editor, "")


class Migration(migrations.Migration):
    dependencies = [
        ("licensing", "0005_usagereconciliationcheckpoint"),
    ]

    operations = [
        # forward only: the added rows are the catalog's own, so there is nothing to undo
        migrations.RunPython(deliver_added_features, migrations.RunPython.noop),
    ]
