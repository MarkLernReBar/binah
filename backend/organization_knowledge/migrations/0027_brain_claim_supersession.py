"""Let a Brain claim say it replaces an older one, and let an admin retire the older one.

Additive. One nullable self-reference, three nullable/blank bookkeeping columns, and a
status check constraint that now also admits ``retired``. No new table, no data rewrite,
no backfill: every existing row keeps its status and has no replacement pointer.

Row-level security is unchanged: ``BrainClaim`` already carries its forced tenant
policy and a column needs no policy of its own.

Rollback is ``migrate organization_knowledge 0026``. Reverse is only safe while no claim
has been retired: it re-adds the two-status constraint, which would refuse a retired row.
"""

from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("organization_knowledge", "0026_brain_roles_and_typed_links"),
    ]

    operations = [
        migrations.AddField(
            model_name="brainclaim",
            name="supersedes_claim",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="superseded_by",
                to="organization_knowledge.brainclaim",
            ),
        ),
        migrations.AddField(
            model_name="brainclaim",
            name="retired_by",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddField(
            model_name="brainclaim",
            name="retired_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="brainclaim",
            name="retired_reason",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AlterField(
            model_name="brainclaim",
            name="status",
            field=models.CharField(
                choices=[
                    ("accepted", "Accepted"),
                    ("proposed", "Proposed"),
                    ("retired", "Retired"),
                ],
                default="proposed",
                max_length=20,
            ),
        ),
        migrations.RemoveConstraint(
            model_name="brainclaim",
            name="ok_brain_claim_status_valid",
        ),
        migrations.AddConstraint(
            model_name="brainclaim",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ["accepted", "proposed", "retired"])),
                name="ok_brain_claim_status_valid",
            ),
        ),
    ]
