"""Add roles and facets to BrainPage, and typed-link fields to BrainLink.

Additive and reversible: eight nullable columns and three check constraints on two
tables that already exist. No new table, no data rewrite, no backfill here (the
``backfill_brain_roles`` command does that, dry run by default). Existing rows keep
``NULL`` in every new column and keep loading as before.

Row-level security is unchanged: both tables already carry their forced tenant
policy, and a nullable column needs no policy of its own.

Rollback is ``migrate organization_knowledge 0025``: it drops the three constraints
and the eight columns.
"""

from django.db import migrations, models

CORE_PREDICATES = [
    "competes_with",
    "offers",
    "uses",
    "integrates_with",
    "replaces",
    "owned_by",
    "invests_in",
    "partners_with",
    "works_at",
    "reports_to",
    "sells_to",
    "member_of",
    "targets",
    "evidences",
    "governs",
    "answers",
    "part_of",
    "serves",
    "related_to",
]
LINK_STATUSES = ["proposed", "accepted", "superseded", "retracted"]
LINK_CONFIDENCES = ["high", "medium", "low"]


class Migration(migrations.Migration):
    dependencies = [
        ("organization_knowledge", "0025_object_type_vocabulary"),
    ]

    operations = [
        migrations.AddField(
            model_name="brainpage",
            name="roles",
            field=models.JSONField(blank=True, default=None, null=True),
        ),
        migrations.AddField(
            model_name="brainpage",
            name="facets",
            field=models.JSONField(blank=True, default=None, null=True),
        ),
        migrations.AddField(
            model_name="brainlink",
            name="predicate",
            field=models.CharField(blank=True, default=None, max_length=40, null=True),
        ),
        migrations.AddField(
            model_name="brainlink",
            name="predicate_label",
            field=models.CharField(blank=True, default=None, max_length=80, null=True),
        ),
        migrations.AddField(
            model_name="brainlink",
            name="as_of",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="brainlink",
            name="valid_to",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="brainlink",
            name="confidence",
            field=models.CharField(blank=True, default=None, max_length=10, null=True),
        ),
        migrations.AddField(
            model_name="brainlink",
            name="status",
            field=models.CharField(blank=True, default=None, max_length=20, null=True),
        ),
        migrations.AddConstraint(
            model_name="brainlink",
            constraint=models.CheckConstraint(
                condition=models.Q(("predicate__isnull", True))
                | models.Q(("predicate__in", CORE_PREDICATES)),
                name="ok_brain_link_predicate_core",
            ),
        ),
        migrations.AddConstraint(
            model_name="brainlink",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__isnull", True))
                | models.Q(("status__in", LINK_STATUSES)),
                name="ok_brain_link_status_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="brainlink",
            constraint=models.CheckConstraint(
                condition=models.Q(("confidence__isnull", True))
                | models.Q(("confidence__in", LINK_CONFIDENCES)),
                name="ok_brain_link_confidence_valid",
            ),
        ),
    ]
