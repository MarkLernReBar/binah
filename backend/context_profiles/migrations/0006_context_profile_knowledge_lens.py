"""Add the versioned knowledge-selection lens to Context Profiles."""

from django.db import migrations, models

import context_profiles.models


class Migration(migrations.Migration):
    dependencies = [
        ("context_profiles", "0005_research_engine_surface"),
    ]

    operations = [
        migrations.AddField(
            model_name="contextprofile",
            name="dimension_filters",
            field=models.JSONField(
                default=context_profiles.models.default_dimension_filters,
                help_text=(
                    "Closed include/exclude dimension lens. Empty dimensions inherit only "
                    "unscoped knowledge attached to explicit runtime anchors."
                ),
            ),
        ),
        migrations.AddField(
            model_name="contextprofile",
            name="source_rules",
            field=models.JSONField(
                default=context_profiles.models.default_source_rules,
                help_text=(
                    "Closed eligible/required/suppressed source rules and deterministic weights."
                ),
            ),
        ),
        migrations.AddField(
            model_name="contextprofile",
            name="conflict_policy",
            field=models.JSONField(
                default=context_profiles.models.default_conflict_policy,
                help_text=(
                    "Closed precedence and disposition for accepted claims carrying explicit "
                    "contradiction references. Additive claims are not treated as conflicts."
                ),
            ),
        ),
    ]
