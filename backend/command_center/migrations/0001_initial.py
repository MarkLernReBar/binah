# Generated for Command Center engine runtime contracts.

import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        ("users", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="EngineRun",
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
                ("runtime_key", models.SlugField(db_index=True, max_length=120)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("created", "Created"),
                            ("running", "Running"),
                            ("blocked", "Blocked"),
                            ("completed", "Completed"),
                            ("failed", "Failed"),
                            ("cancelled", "Cancelled"),
                        ],
                        default="created",
                        max_length=20,
                    ),
                ),
                (
                    "safety_mode",
                    models.CharField(
                        choices=[
                            ("read_only", "Read Only"),
                            ("dry_run", "Dry Run"),
                            ("contract_gated", "Contract Gated"),
                        ],
                        db_index=True,
                        default="dry_run",
                        max_length=20,
                    ),
                ),
                (
                    "context_profile_id",
                    models.CharField(blank=True, db_index=True, max_length=120),
                ),
                ("source_contract_key", models.CharField(blank=True, max_length=120)),
                (
                    "subject_id",
                    models.CharField(blank=True, db_index=True, max_length=160),
                ),
                ("current_step_key", models.CharField(blank=True, max_length=120)),
                ("blocked_reason", models.TextField(blank=True)),
                ("metadata", models.JSONField(blank=True, default=dict)),
                ("value_attribution", models.JSONField(blank=True, default=dict)),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                (
                    "initiated_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="command_center_engine_runs",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="command_center_engine_runs",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(
                        fields=["organization", "engine_key", "status"],
                        name="command_cen_organiz_417f9b_idx",
                    ),
                    models.Index(
                        fields=["organization", "runtime_key", "status"],
                        name="command_cen_organiz_d3bd13_idx",
                    ),
                    models.Index(
                        fields=["organization", "created_at"],
                        name="command_cen_organiz_94566c_idx",
                    ),
                    models.Index(
                        fields=["engine_key", "status"],
                        name="command_cen_engine__04b991_idx",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="EngineRunStep",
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
                ("step_key", models.SlugField(max_length=120)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("running", "Running"),
                            ("blocked", "Blocked"),
                            ("completed", "Completed"),
                            ("failed", "Failed"),
                            ("skipped", "Skipped"),
                        ],
                        default="pending",
                        max_length=20,
                    ),
                ),
                ("module_key", models.SlugField(blank=True, max_length=80)),
                ("capability_key", models.SlugField(blank=True, max_length=120)),
                (
                    "agent_run_id",
                    models.CharField(blank=True, db_index=True, max_length=160),
                ),
                (
                    "langfuse_trace_id",
                    models.CharField(blank=True, db_index=True, max_length=160),
                ),
                (
                    "policy_decision_id",
                    models.CharField(blank=True, db_index=True, max_length=160),
                ),
                ("blocked_reason", models.TextField(blank=True)),
                ("input_summary", models.JSONField(blank=True, default=dict)),
                ("output_summary", models.JSONField(blank=True, default=dict)),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="command_center_engine_run_steps",
                        to="users.organization",
                    ),
                ),
                (
                    "run",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="steps",
                        to="command_center.enginerun",
                    ),
                ),
            ],
            options={
                "ordering": ["created_at"],
                "indexes": [
                    models.Index(
                        fields=["organization", "status"],
                        name="command_cen_organiz_538bea_idx",
                    ),
                    models.Index(
                        fields=["run", "status"],
                        name="command_cen_run_id_207f09_idx",
                    ),
                    models.Index(
                        fields=["module_key", "capability_key"],
                        name="command_cen_module__a17ad8_idx",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="EngineEvent",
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
                ("event_type", models.SlugField(db_index=True, max_length=120)),
                (
                    "severity",
                    models.CharField(
                        choices=[
                            ("info", "Info"),
                            ("warning", "Warning"),
                            ("error", "Error"),
                            ("blocker", "Blocker"),
                        ],
                        default="info",
                        max_length=20,
                    ),
                ),
                ("message", models.TextField(blank=True)),
                (
                    "agent_trace_id",
                    models.CharField(blank=True, db_index=True, max_length=160),
                ),
                (
                    "policy_decision_id",
                    models.CharField(blank=True, db_index=True, max_length=160),
                ),
                (
                    "data_movement_event_id",
                    models.CharField(blank=True, db_index=True, max_length=160),
                ),
                (
                    "approval_decision_id",
                    models.CharField(blank=True, db_index=True, max_length=160),
                ),
                (
                    "integration_readback_id",
                    models.CharField(blank=True, db_index=True, max_length=160),
                ),
                ("payload", models.JSONField(blank=True, default=dict)),
                ("value_delta", models.JSONField(blank=True, default=dict)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="command_center_engine_events",
                        to="users.organization",
                    ),
                ),
                (
                    "run",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="events",
                        to="command_center.enginerun",
                    ),
                ),
                (
                    "step",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="events",
                        to="command_center.enginerunstep",
                    ),
                ),
            ],
            options={
                "ordering": ["created_at"],
                "indexes": [
                    models.Index(
                        fields=["organization", "event_type"],
                        name="command_cen_organiz_5fe1ef_idx",
                    ),
                    models.Index(
                        fields=["run", "event_type"],
                        name="command_cen_run_id_a34a2e_idx",
                    ),
                    models.Index(
                        fields=["severity", "created_at"],
                        name="command_cen_severit_f5ea4d_idx",
                    ),
                ],
            },
        ),
        migrations.AddConstraint(
            model_name="enginerunstep",
            constraint=models.UniqueConstraint(
                fields=("run", "step_key"),
                name="command_center_engine_step_run_key_uniq",
            ),
        ),
    ]
