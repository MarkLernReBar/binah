"""Bind accepted knowledge to exact organization-owned entity identities."""

import django.contrib.postgres.indexes
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("organization_knowledge", "0005_context_profile_dimensions"),
    ]

    operations = [
        migrations.AddField(
            model_name="knowledgecandidate",
            name="anchor_refs",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="acceptedknowledgerevision",
            name="anchor_refs",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="acceptedknowledgerelationship",
            name="evidence_revision",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="evidenced_relationships",
                to="organization_knowledge.acceptedknowledgerevision",
            ),
        ),
        migrations.AddIndex(
            model_name="knowledgecandidate",
            index=django.contrib.postgres.indexes.GinIndex(
                fields=["anchor_refs"], name="ok_candidate_anchors_gin"
            ),
        ),
        migrations.AddIndex(
            model_name="acceptedknowledgerevision",
            index=django.contrib.postgres.indexes.GinIndex(
                fields=["anchor_refs"], name="ok_revision_anchors_gin"
            ),
        ),
    ]
