"""The always-on mark, the visibility target and the core-pack exception grant.

Additive only, and the order is the contract's (D50 clause 4,
``docs/contracts/organization-knowledge/brain-core-pack.md``): the vocabulary
lands, existing rows are inventoried and backfilled, and only then does an
unknown level refuse at accept, at the mark, at every read and at publication.
Refusing first would silently remove a page the product already serves.

Three columns on ``BrainPage``:

* ``always_on`` -- the mark a person ticks on the review card. Type alone cannot
  choose the core, because the first client bundle holds 41 core-type pages and 30
  of them are dated ``goal-metric`` rows.
* ``visibility_team_key`` and ``visibility_roles`` -- the target a non-``org``
  visibility level resolves against. A level is not an audience, and a level
  whose target does not resolve is refused rather than widened to ``org``.

One new table, ``BrainCorePackException``: the recorded grant that admits an
organization's core over its token cap. It ships its fail-closed FORCED policy
in this same founding migration, in the five ordered steps the tenant-data rule
requires (create; ENABLE; seed; CREATE POLICY with bare-equality ``USING`` and
``WITH CHECK``; FORCE last). It has no seed step because a grant is a human
decision and this migration writes none.

The backfill is deliberately narrow: a blank level becomes ``org``, which is
what every reader already assumed, and an unknown non-blank level is left
exactly as it is so it refuses at the read. Nothing here invents a team key, a
visibility role or a private author, because inventing one would widen a page.
"""

import django.db.models.deletion
import django.db.models.manager
import uuid
from django.db import migrations, models

TABLE = "organization_knowledge_braincorepackexception"
POLICY = f"{TABLE}_strict_tenant_isolation"

#: Bounded backfill sizes: the gate refuses an unbounded write inside a migration.
BACKFILL_ROWS = 500
BACKFILL_ORGANIZATIONS = 5000


def apply_security(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(
        f"""
ALTER TABLE "{TABLE}" ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "{POLICY}" ON "{TABLE}";
CREATE POLICY "{POLICY}" ON "{TABLE}"
  USING (organization_id::text = current_setting('app.org_id', true))
  WITH CHECK (organization_id::text = current_setting('app.org_id', true));
ALTER TABLE "{TABLE}" FORCE ROW LEVEL SECURITY;
"""
    )


def reverse_security(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(
        f"""
DROP POLICY IF EXISTS "{POLICY}" ON "{TABLE}";
ALTER TABLE "{TABLE}" NO FORCE ROW LEVEL SECURITY;
ALTER TABLE "{TABLE}" DISABLE ROW LEVEL SECURITY;
"""
    )


def backfill_blank_visibility(apps, schema_editor):
    """Inventory then backfill: a blank level becomes ``org``, an unknown one stays.

    ``org`` is what every reader already assumed for a blank row, so the backfill
    changes no behaviour. An unknown non-blank value is left untouched on purpose:
    it refuses at the read, which is the fail-closed direction, and a person can
    correct it through the review card.

    ``brainpage`` is FORCED fail-closed, so the migrator is subject to the policy:
    the write runs one short transaction per organization behind
    ``bind_organization_migration_session``, the only admissible writer for an
    org-bearing table inside a migration. A raw ``set_config`` does not count.
    """

    from django.db import transaction

    from tenancy.rls import bind_organization_migration_session

    connection = schema_editor.connection
    Organization = apps.get_model("users", "Organization")
    BrainPage = apps.get_model("organization_knowledge", "BrainPage")
    postgres = connection.vendor == "postgresql"
    organization_ids = list(
        Organization._default_manager.using(connection.alias)
        .order_by("id")
        .values_list("id", flat=True)[:BACKFILL_ORGANIZATIONS]
    )
    for organization_id in organization_ids:
        if postgres:
            with transaction.atomic(using=connection.alias):
                if not bind_organization_migration_session(
                    str(organization_id), using=connection.alias
                ):
                    raise RuntimeError(
                        "blank visibility backfill could not bind the organization"
                    )
                _blank_rows_of(connection, BrainPage, organization_id)
        else:
            _blank_rows_of(connection, BrainPage, organization_id)


def _blank_rows_of(connection, BrainPage, organization_id) -> None:
    """Rewrite one organization's blank levels in bounded slices.

    A blank level is what every reader already assumed to be ``org``, so this
    changes no behaviour. The loop is sliced so a large Brain is walked in
    bounded batches rather than one unbounded update, and it stops when a slice
    comes back empty.
    """

    while True:
        rows = list(
            BrainPage._default_manager.using(connection.alias)
            .filter(organization_id=organization_id, visibility="")
            .order_by("id")[:BACKFILL_ROWS]
        )
        if not rows:
            return
        for page in rows:
            page.visibility = "org"
            page.save(using=connection.alias, update_fields=["visibility"])


def reverse_backfill(apps, schema_editor):
    """The column keeps its values; nothing to undo."""


class Migration(migrations.Migration):

    dependencies = [
        ("organization_knowledge", "0034_brain_page_edit_page_change_fields"),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="brainpage",
            name="always_on",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="brainpage",
            name="visibility_roles",
            field=models.JSONField(blank=True, default=None, null=True),
        ),
        migrations.AddField(
            model_name="brainpage",
            name="visibility_team_key",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
        migrations.CreateModel(
            name="BrainCorePackException",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("measured_tokens", models.PositiveIntegerField()),
                ("cap_at_grant", models.PositiveIntegerField()),
                ("reason", models.TextField()),
                ("approver", models.CharField(max_length=255)),
                ("granted_at", models.DateTimeField()),
                ("expires_at", models.DateTimeField()),
                ("audit_ref", models.CharField(max_length=255)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="brain_core_pack_exceptions",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["-granted_at", "id"],
                "indexes": [
                    models.Index(
                        fields=["organization", "expires_at"],
                        name="ok_brain_core_exc_expiry_idx",
                    )
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("reason", ""), _negated=True),
                        name="ok_brain_core_exception_reason_nonempty",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("approver", ""), _negated=True),
                        name="ok_brain_core_exception_approver_nonempty",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("audit_ref", ""), _negated=True),
                        name="ok_brain_core_exception_audit_nonempty",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("measured_tokens__gt", 0), ("cap_at_grant__gt", 0)
                        ),
                        name="ok_brain_core_exception_sizes_positive",
                    ),
                ],
            },
            managers=[
                ("all_objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.RunPython(backfill_blank_visibility, reverse_backfill),
        migrations.RunPython(apply_security, reverse_security),
    ]
