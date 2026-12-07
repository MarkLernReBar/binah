# Generated for Command Center integration field mapping contracts.

import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("command_center", "0004_moduleenablement_engineenablement"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="IntegrationFieldMapping",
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
                ("object_type", models.SlugField(db_index=True, max_length=80)),
                ("mapping_key", models.SlugField(db_index=True, max_length=160)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("draft", "Draft"),
                            ("active", "Active"),
                            ("needs_review", "Needs Review"),
                            ("disabled", "Disabled"),
                        ],
                        default="draft",
                        max_length=20,
                    ),
                ),
                (
                    "direction",
                    models.CharField(
                        choices=[
                            ("inbound", "Inbound"),
                            ("outbound", "Outbound"),
                            ("bidirectional", "Bidirectional"),
                        ],
                        db_index=True,
                        default="outbound",
                        max_length=20,
                    ),
                ),
                ("source_field", models.CharField(blank=True, max_length=160)),
                ("canonical_field", models.CharField(db_index=True, max_length=160)),
                ("provider_field", models.CharField(db_index=True, max_length=160)),
                ("required", models.BooleanField(db_index=True, default=True)),
                ("transform", models.JSONField(blank=True, default=dict)),
                ("validation", models.JSONField(blank=True, default=dict)),
                ("notes", models.TextField(blank=True)),
                ("version", models.PositiveIntegerField(default=1)),
                (
                    "configured_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="command_center_integration_field_mappings",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="command_center_integration_field_mappings",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": [
                    "engine_key",
                    "provider_key",
                    "object_type",
                    "mapping_key",
                    "-version",
                ],
                "indexes": [
                    models.Index(
                        fields=["organization", "engine_key", "provider_key", "status"],
                        name="command_cen_organiz_1fd842_idx",
                    ),
                    models.Index(
                        fields=["provider_key", "object_type", "status"],
                        name="cmd_cen_prov_obj_stat_idx",
                    ),
                    models.Index(
                        fields=["engine_key", "canonical_field"],
                        name="command_cen_engine__c5cf31_idx",
                    ),
                ],
            },
        ),
        migrations.AddConstraint(
            model_name="integrationfieldmapping",
            constraint=models.UniqueConstraint(
                fields=(
                    "organization",
                    "engine_key",
                    "provider_key",
                    "object_type",
                    "mapping_key",
                    "version",
                ),
                name="command_center_field_mapping_version_uniq",
            ),
        ),
    ]
