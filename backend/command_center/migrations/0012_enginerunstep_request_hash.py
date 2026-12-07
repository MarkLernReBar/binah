import django.db.models.deletion
import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("command_center", "0011_scheduledsweeprun"),
    ]

    operations = [
        migrations.AddField(
            model_name="enginerunstep",
            name="request_hash",
            field=models.CharField(blank=True, db_index=True, default="", max_length=64),
        ),
        migrations.CreateModel(
            name="CapabilityInvocationReceipt",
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
                ("receipt_id", models.UUIDField(default=uuid.uuid4, editable=False, unique=True)),
                ("action_key", models.CharField(db_index=True, max_length=255)),
                ("action_version", models.PositiveIntegerField()),
                ("request_hash", models.CharField(db_index=True, max_length=64)),
                ("idempotency_key", models.CharField(blank=True, default="", max_length=255)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("succeeded", "Succeeded"),
                            ("denied", "Denied"),
                            ("failed", "Failed"),
                        ],
                        db_index=True,
                        default="pending",
                        max_length=20,
                    ),
                ),
                ("principal_kind", models.CharField(max_length=20)),
                ("principal_subject", models.CharField(max_length=255)),
                ("effect", models.CharField(max_length=32)),
                ("mode", models.CharField(max_length=20)),
                ("step_key", models.CharField(blank=True, default="", max_length=120)),
                ("receipt_payload", models.JSONField(blank=True, default=dict)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="capability_invocation_receipts",
                        to="users.organization",
                    ),
                ),
                (
                    "run",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="capability_receipts",
                        to="command_center.enginerun",
                    ),
                ),
            ],
            options={"ordering": ["-created_at"]},
        ),
        migrations.AddConstraint(
            model_name="capabilityinvocationreceipt",
            constraint=models.UniqueConstraint(
                condition=models.Q(("idempotency_key", ""), _negated=True),
                fields=("organization", "action_key", "action_version", "idempotency_key"),
                name="cc_cap_receipt_idempotency_uniq",
            ),
        ),
        migrations.AddIndex(
            model_name="capabilityinvocationreceipt",
            index=models.Index(
                fields=["organization", "action_key", "status"],
                name="cc_cap_receipt_action_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="capabilityinvocationreceipt",
            index=models.Index(
                fields=["organization", "run", "step_key"],
                name="cc_cap_receipt_run_step_idx",
            ),
        ),
    ]
