"""Persist immutable generic dimensions used by Context Profile lenses."""

import django.contrib.postgres.indexes
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("organization_knowledge", "0004_runtime_prerequisites"),
    ]

    operations = [
        migrations.AddField(
            model_name="knowledgecandidate",
            name="context_dimensions",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name="acceptedknowledgeprojection",
            name="context_dimensions",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name="acceptedknowledgerevision",
            name="context_dimensions",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddIndex(
            model_name="acceptedknowledgeprojection",
            index=django.contrib.postgres.indexes.GinIndex(
                fields=["context_dimensions"],
                name="ok_accepted_dims_gin",
            ),
        ),
        migrations.AddIndex(
            model_name="acceptedknowledgerevision",
            index=django.contrib.postgres.indexes.GinIndex(
                fields=["context_dimensions"],
                name="ok_revision_dims_gin",
            ),
        ),
    ]
