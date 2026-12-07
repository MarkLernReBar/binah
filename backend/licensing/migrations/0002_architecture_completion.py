# Generated manually for architecture completion slice

from django.db import migrations, models
import django.db.models.deletion
import uuid


class Migration(migrations.Migration):

    dependencies = [
        ("licensing", "0001_initial"),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="UsageRollup",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("meter_key", models.SlugField(db_index=True, max_length=80)),
                ("period_start", models.DateField(db_index=True)),
                ("quantity_total", models.BigIntegerField(default=0)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="licensing_usage_rollups",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["organization", "meter_key", "period_start"],
                        name="licensing_rollup_org_meter_idx",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="QuotaPolicy",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("meter_key", models.SlugField(db_index=True, max_length=80)),
                ("hard_limit", models.BigIntegerField(blank=True, null=True)),
                ("overage_allowed", models.BooleanField(default=False)),
                ("overage_unit_price_cents", models.PositiveIntegerField(blank=True, null=True)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="quota_policies",
                        to="users.organization",
                    ),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="usagerollup",
            constraint=models.UniqueConstraint(
                fields=("organization", "meter_key", "period_start"),
                name="licensing_usage_rollup_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="quotapolicy",
            constraint=models.UniqueConstraint(
                fields=("organization", "meter_key"), name="licensing_quota_policy_uniq"
            ),
        ),
    ]
