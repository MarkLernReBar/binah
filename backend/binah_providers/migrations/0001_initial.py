"""Initial provider-layer schema: provider settings, weekly reads, private notes."""

from __future__ import annotations

import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies: list[tuple[str, str]] = []

    operations = [
        migrations.CreateModel(
            name="ProviderSettings",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("organization_id", models.UUIDField(db_index=True, unique=True)),
                ("provider", models.CharField(max_length=32)),
                ("model", models.CharField(blank=True, max_length=200)),
                ("simple_model", models.CharField(blank=True, max_length=200)),
                ("api_base_url", models.CharField(blank=True, max_length=500)),
                ("is_enabled", models.BooleanField(default=False)),
                ("api_key_ciphertext", models.TextField(blank=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "verbose_name": "provider settings",
                "verbose_name_plural": "provider settings",
            },
        ),
        migrations.CreateModel(
            name="ObservationPeriodRead",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("organization_id", models.UUIDField(db_index=True)),
                ("observation_type", models.CharField(max_length=64)),
                ("surface", models.CharField(max_length=64)),
                ("population_id", models.CharField(max_length=80)),
                ("population_size", models.PositiveIntegerField(default=0)),
                ("measured_count", models.PositiveIntegerField(default=0)),
                ("period_start", models.DateField()),
                ("period_end", models.DateField()),
                ("actual", models.FloatField(default=0.0)),
                ("target", models.FloatField(default=0.0)),
                ("outage", models.BooleanField(default=False)),
                ("measured_at", models.DateTimeField()),
                ("read_id", models.CharField(max_length=200)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=(
                            "organization_id",
                            "observation_type",
                            "surface",
                            "population_id",
                            "period_start",
                        ),
                        name="binah_unique_read_per_week",
                    )
                ],
                "indexes": [
                    models.Index(fields=("organization_id", "period_start"), name="binah_read_org_week")
                ],
            },
        ),
        migrations.CreateModel(
            name="PrivateNote",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("organization_id", models.UUIDField(db_index=True)),
                ("agent_key", models.CharField(max_length=80)),
                ("actor_key", models.CharField(blank=True, max_length=120)),
                ("audience", models.CharField(max_length=16)),
                ("file_path", models.CharField(max_length=400)),
                ("content", models.TextField()),
                ("envelope", models.JSONField(default=dict)),
                ("source_grants", models.JSONField(default=list)),
                ("expires_at", models.DateTimeField(blank=True, null=True)),
                ("written_at", models.DateTimeField()),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("organization_id", "agent_key", "audience", "actor_key", "file_path"),
                        name="binah_unique_note_path",
                    )
                ],
                "indexes": [
                    models.Index(
                        fields=("organization_id", "agent_key", "audience"), name="binah_note_scope"
                    )
                ],
            },
        ),
    ]
