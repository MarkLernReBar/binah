"""Add the per-organization object-type vocabulary (Level 2).

Additive only: one new table, no backfill, no altered column, no data rewrite.
An empty table is the correct starting state — every value the library already
declares resolves without a row, and a tenant that wants its own subject names
adds them here.

The table is configuration as data, not a second identity authority: it maps a
tenant label to one closed core kind, and nothing in it resolves a subject.
``object_type`` values that predate this table are reported, never rewritten.

Security ships in this migration: ENABLE plus FORCE ROW LEVEL SECURITY with a
bare-equality USING and WITH CHECK on ``app.org_id``, under the strict policy
name the G10 census recognizes.
"""

import uuid

import django.db.models.deletion
from django.db import migrations, models

TABLE = "organization_knowledge_knowledgeobjecttypelabel"
POLICY = f"{TABLE}_strict_tenant_isolation"


def apply_security(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(
        f"""
ALTER TABLE "{TABLE}" ENABLE ROW LEVEL SECURITY;
ALTER TABLE "{TABLE}" FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "{POLICY}" ON "{TABLE}";
CREATE POLICY "{POLICY}" ON "{TABLE}"
  USING (organization_id::text = current_setting('app.org_id', true))
  WITH CHECK (organization_id::text = current_setting('app.org_id', true));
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


class Migration(migrations.Migration):

    dependencies = [
        ("organization_knowledge", "0024_library_version_guard"),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="KnowledgeObjectTypeLabel",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("label_key", models.CharField(max_length=120)),
                ("display_label", models.CharField(max_length=200)),
                ("core_kind", models.CharField(max_length=40)),
                ("display_order", models.PositiveSmallIntegerField(default=0)),
                (
                    "status",
                    models.CharField(db_index=True, default="confirmed", max_length=20),
                ),
                ("proposal", models.JSONField(blank=True, default=dict)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="knowledge_object_type_labels",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["display_order", "label_key", "id"],
            },
            # The model declares `all_objects = Manager()` beside the default
            # manager, and Django records managers in the migration state. Omitting
            # them here makes `makemigrations` want an AlterModelManagers straight
            # after the CreateModel; 0001 and 0003 declare them the same way.
            managers=[
                ("all_objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.AddConstraint(
            model_name="knowledgeobjecttypelabel",
            constraint=models.UniqueConstraint(
                fields=("organization", "label_key"), name="ok_object_type_label_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgeobjecttypelabel",
            constraint=models.CheckConstraint(
                condition=~models.Q(label_key=""),
                name="ok_object_type_label_key_nonempty",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgeobjecttypelabel",
            constraint=models.CheckConstraint(
                condition=~models.Q(display_label=""),
                name="ok_object_type_label_display_nonempty",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgeobjecttypelabel",
            constraint=models.CheckConstraint(
                condition=~models.Q(core_kind=""),
                name="ok_object_type_label_kind_nonempty",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgeobjecttypelabel",
            constraint=models.CheckConstraint(
                condition=models.Q(status__in=["proposed", "confirmed"]),
                name="ok_object_type_label_status_valid",
            ),
        ),
        migrations.AddIndex(
            model_name="knowledgeobjecttypelabel",
            index=models.Index(
                fields=["organization", "core_kind"], name="ok_object_type_label_kind_idx"
            ),
        ),
        migrations.RunPython(apply_security, reverse_security),
    ]
