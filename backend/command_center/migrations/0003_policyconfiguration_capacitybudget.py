# Generated for Command Center policy configuration and capacity budgets.

import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("command_center", "0002_policydecision_datamovementevent_alertevent"),
        ("users", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="PolicyConfiguration",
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
                ("policy_category", models.SlugField(db_index=True, max_length=80)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("draft", "Draft"),
                            ("active", "Active"),
                            ("disabled", "Disabled"),
                        ],
                        default="draft",
                        max_length=20,
                    ),
                ),
                ("mode", models.CharField(blank=True, max_length=80)),
                ("config", models.JSONField(blank=True, default=dict)),
                ("required_contracts", models.JSONField(blank=True, default=list)),
                ("version", models.PositiveIntegerField(default=1)),
                ("effective_at", models.DateTimeField(blank=True, null=True)),
                ("expires_at", models.DateTimeField(blank=True, null=True)),
                (
                    "configured_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="command_center_policy_configurations",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="command_center_policy_configurations",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["engine_key", "policy_category", "policy_key", "-version"],
                "indexes": [
                    models.Index(
                        fields=["organization", "engine_key", "status"],
                        name="command_cen_organiz_2dbbe3_idx",
                    ),
                    models.Index(
                        fields=["organization", "policy_category", "status"],
                        name="command_cen_organiz_78a4e6_idx",
                    ),
                    models.Index(
                        fields=["engine_key", "policy_key", "status"],
                        name="command_cen_engine__f704af_idx",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="CapacityBudget",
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
                ("budget_key", models.SlugField(db_index=True, max_length=120)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("draft", "Draft"),
                            ("active", "Active"),
                            ("disabled", "Disabled"),
                        ],
                        default="draft",
                        max_length=20,
                    ),
                ),
                (
                    "scope",
                    models.CharField(default="organization_engine", max_length=80),
                ),
                ("max_concurrent_runs", models.PositiveIntegerField(default=1)),
                ("max_ready_records_per_run", models.PositiveIntegerField(default=0)),
                ("max_crm_writes_per_run", models.PositiveIntegerField(default=0)),
                ("max_sends_per_day", models.PositiveIntegerField(default=0)),
                ("max_rep_tasks_per_day", models.PositiveIntegerField(default=0)),
                ("config", models.JSONField(blank=True, default=dict)),
                ("version", models.PositiveIntegerField(default=1)),
                ("effective_at", models.DateTimeField(blank=True, null=True)),
                ("expires_at", models.DateTimeField(blank=True, null=True)),
                (
                    "configured_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="command_center_capacity_budgets",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="command_center_capacity_budgets",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["engine_key", "budget_key", "-version"],
                "indexes": [
                    models.Index(
                        fields=["organization", "engine_key", "status"],
                        name="command_cen_organiz_a57386_idx",
                    ),
                    models.Index(
                        fields=["engine_key", "budget_key", "status"],
                        name="command_cen_engine__c8b565_idx",
                    ),
                ],
            },
        ),
        migrations.AddConstraint(
            model_name="policyconfiguration",
            constraint=models.UniqueConstraint(
                fields=("organization", "engine_key", "policy_key", "version"),
                name="command_center_policy_config_version_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="capacitybudget",
            constraint=models.UniqueConstraint(
                fields=("organization", "engine_key", "budget_key", "version"),
                name="command_center_capacity_budget_version_uniq",
            ),
        ),
    ]
