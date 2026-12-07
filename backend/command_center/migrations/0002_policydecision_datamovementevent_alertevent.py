# Generated for Command Center policy, data movement, and alert audit records.

import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("command_center", "0001_initial"),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="PolicyDecision",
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
                ("engine_key", models.SlugField(db_index=True, max_length=80)),
                ("policy_key", models.SlugField(db_index=True, max_length=120)),
                ("policy_category", models.SlugField(blank=True, max_length=80)),
                (
                    "decision",
                    models.CharField(
                        choices=[
                            ("allow", "Allow"),
                            ("block", "Block"),
                            ("review", "Needs Review"),
                            ("transform", "Transform"),
                        ],
                        db_index=True,
                        max_length=20,
                    ),
                ),
                ("reason_code", models.SlugField(blank=True, max_length=120)),
                ("input_summary", models.JSONField(blank=True, default=dict)),
                ("output_summary", models.JSONField(blank=True, default=dict)),
                ("evidence", models.JSONField(blank=True, default=list)),
                (
                    "decided_by",
                    models.CharField(default="platform_policy", max_length=80),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="command_center_policy_decisions",
                        to="users.organization",
                    ),
                ),
                (
                    "run",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="policy_decisions",
                        to="command_center.enginerun",
                    ),
                ),
                (
                    "step",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="policy_decisions",
                        to="command_center.enginerunstep",
                    ),
                ),
            ],
            options={
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(
                        fields=["organization", "engine_key", "policy_key"],
                        name="command_cen_organiz_cbb55d_idx",
                    ),
                    models.Index(
                        fields=["organization", "decision", "created_at"],
                        name="command_cen_organiz_d5a06f_idx",
                    ),
                    models.Index(
                        fields=["run", "policy_key"],
                        name="command_cen_run_id_fa171d_idx",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="DataMovementEvent",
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
                ("engine_key", models.SlugField(db_index=True, max_length=80)),
                ("provider_key", models.SlugField(db_index=True, max_length=80)),
                ("object_type", models.SlugField(blank=True, max_length=80)),
                (
                    "operation",
                    models.CharField(
                        choices=[
                            ("read", "Read"),
                            ("dry_run_write", "Dry-run Write"),
                            ("write", "Write"),
                            ("readback", "Readback"),
                            ("validation", "Validation"),
                        ],
                        db_index=True,
                        max_length=20,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("planned", "Planned"),
                            ("skipped", "Skipped"),
                            ("blocked", "Blocked"),
                            ("succeeded", "Succeeded"),
                            ("failed", "Failed"),
                        ],
                        db_index=True,
                        max_length=20,
                    ),
                ),
                (
                    "mode",
                    models.CharField(db_index=True, default="dry_run", max_length=40),
                ),
                (
                    "idempotency_key",
                    models.CharField(blank=True, db_index=True, max_length=160),
                ),
                (
                    "payload_hash",
                    models.CharField(blank=True, db_index=True, max_length=128),
                ),
                ("lineage_ids", models.JSONField(blank=True, default=list)),
                ("safe_preview", models.JSONField(blank=True, default=dict)),
                ("blocked_reason", models.TextField(blank=True)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="command_center_data_movement_events",
                        to="users.organization",
                    ),
                ),
                (
                    "run",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="data_movement_events",
                        to="command_center.enginerun",
                    ),
                ),
                (
                    "step",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="data_movement_events",
                        to="command_center.enginerunstep",
                    ),
                ),
            ],
            options={
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(
                        fields=["organization", "engine_key", "provider_key"],
                        name="command_cen_organiz_f331b4_idx",
                    ),
                    models.Index(
                        fields=["organization", "operation", "status"],
                        name="command_cen_organiz_65debc_idx",
                    ),
                    models.Index(
                        fields=["run", "operation", "status"],
                        name="command_cen_run_id_87f8ab_idx",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="AlertEvent",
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
                (
                    "engine_key",
                    models.SlugField(blank=True, db_index=True, max_length=80),
                ),
                (
                    "module_key",
                    models.SlugField(blank=True, db_index=True, max_length=80),
                ),
                (
                    "provider_key",
                    models.SlugField(blank=True, db_index=True, max_length=80),
                ),
                ("category", models.SlugField(db_index=True, max_length=80)),
                (
                    "severity",
                    models.CharField(
                        choices=[
                            ("info", "Info"),
                            ("warning", "Warning"),
                            ("error", "Error"),
                            ("critical", "Critical"),
                        ],
                        db_index=True,
                        max_length=20,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("open", "Open"),
                            ("acknowledged", "Acknowledged"),
                            ("resolved", "Resolved"),
                        ],
                        default="open",
                        max_length=20,
                    ),
                ),
                ("title", models.CharField(max_length=255)),
                ("message", models.TextField(blank=True)),
                ("audience", models.JSONField(blank=True, default=list)),
                ("delivery_preferences", models.JSONField(blank=True, default=dict)),
                ("payload", models.JSONField(blank=True, default=dict)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="command_center_alert_events",
                        to="users.organization",
                    ),
                ),
                (
                    "run",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="alert_events",
                        to="command_center.enginerun",
                    ),
                ),
            ],
            options={
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(
                        fields=["organization", "status", "severity"],
                        name="command_cen_organiz_97a83e_idx",
                    ),
                    models.Index(
                        fields=["organization", "category", "created_at"],
                        name="command_cen_organiz_98cdf5_idx",
                    ),
                    models.Index(
                        fields=["engine_key", "status"],
                        name="command_cen_engine__5f2f8d_idx",
                    ),
                    models.Index(
                        fields=["module_key", "status"],
                        name="command_cen_module__519be1_idx",
                    ),
                ],
            },
        ),
    ]
