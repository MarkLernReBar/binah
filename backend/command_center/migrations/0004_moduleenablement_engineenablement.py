# Generated for Command Center module and engine enablement records.

import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("command_center", "0003_policyconfiguration_capacitybudget"),
        ("users", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ModuleEnablement",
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
                ("module_key", models.SlugField(db_index=True, max_length=80)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("draft", "Draft"),
                            ("enabled", "Enabled"),
                            ("disabled", "Disabled"),
                            ("deprecated", "Deprecated"),
                        ],
                        default="draft",
                        max_length=20,
                    ),
                ),
                (
                    "contract_key",
                    models.CharField(blank=True, db_index=True, max_length=160),
                ),
                ("route_prefix", models.CharField(blank=True, max_length=160)),
                ("display_order", models.PositiveIntegerField(default=100)),
                ("pinned", models.BooleanField(default=False)),
                ("config", models.JSONField(blank=True, default=dict)),
                ("enabled_at", models.DateTimeField(blank=True, null=True)),
                (
                    "enabled_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="command_center_module_enablements",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="command_center_module_enablements",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["display_order", "module_key"],
                "indexes": [
                    models.Index(
                        fields=["organization", "status", "display_order"],
                        name="command_cen_organiz_b1a1f6_idx",
                    ),
                    models.Index(
                        fields=["organization", "pinned", "status"],
                        name="command_cen_organiz_b5f73d_idx",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="EngineEnablement",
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
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("draft", "Draft"),
                            ("enabled", "Enabled"),
                            ("paused", "Paused"),
                            ("disabled", "Disabled"),
                            ("deprecated", "Deprecated"),
                        ],
                        default="draft",
                        max_length=20,
                    ),
                ),
                (
                    "contract_key",
                    models.CharField(blank=True, db_index=True, max_length=160),
                ),
                ("runtime_key", models.SlugField(blank=True, max_length=120)),
                ("primary_module_key", models.SlugField(blank=True, max_length=80)),
                ("pinned", models.BooleanField(default=False)),
                ("config", models.JSONField(blank=True, default=dict)),
                ("enabled_at", models.DateTimeField(blank=True, null=True)),
                (
                    "enabled_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="command_center_engine_enablements",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="command_center_engine_enablements",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["engine_key"],
                "indexes": [
                    models.Index(
                        fields=["organization", "status"],
                        name="command_cen_organiz_292e69_idx",
                    ),
                    models.Index(
                        fields=["organization", "pinned", "status"],
                        name="command_cen_organiz_60445b_idx",
                    ),
                    models.Index(
                        fields=["engine_key", "runtime_key"],
                        name="command_cen_engine__f7d2ab_idx",
                    ),
                ],
            },
        ),
        migrations.AddConstraint(
            model_name="moduleenablement",
            constraint=models.UniqueConstraint(
                fields=("organization", "module_key"),
                name="command_center_module_enablement_org_key_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="engineenablement",
            constraint=models.UniqueConstraint(
                fields=("organization", "engine_key"),
                name="command_center_engine_enablement_org_key_uniq",
            ),
        ),
    ]
