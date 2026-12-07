"""Initial trainer schema, rebased onto ``users.0001_initial``.

The source splits this across three migrations:

* ``0001_initial`` — both tables, depending on ``ai_learning.0008_contextprofile``;
* ``0002_trainersession_metadata`` — adds ``metadata`` (the recenter provenance
  blob);
* ``0003_alter_trainersession_context_profile`` — a ``SeparateDatabaseAndState``
  retarget of the profile FK from ``ai_learning`` to the extracted
  ``context_profiles`` app, with no database operation because the table name
  did not change.

None of those three intermediate states can exist in a new product: there is no
``ai_learning`` to migrate away from, and the retarget in 0003 is the END state.
So a fresh initial carries ``metadata`` inline and points straight at
``context_profiles.contextprofile``.

DEPENDENCIES: ``users.0001_initial`` (the tenant and the auth user) and
``context_profiles.0001_initial`` (the calibrated profile). The latter is itself
rebased onto ``users.0001_initial`` and on nothing else, so this chain has no
edge into the source tree's ``ai_learning`` or into any app this product does not
ship.
"""

from __future__ import annotations

import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        ("context_profiles", "0001_initial"),
        ("users", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="TrainerSession",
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
                (
                    "purpose",
                    models.CharField(
                        choices=[
                            ("initial_calibration", "Initial calibration"),
                            ("recentering", "Re-centering"),
                        ],
                        default="initial_calibration",
                        max_length=32,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("generating", "Generating"),
                            ("prescreening", "Pre-screening"),
                            ("ready", "Ready"),
                            ("in_progress", "In progress"),
                            ("completed", "Completed"),
                            ("applied", "Applied"),
                            ("discarded", "Discarded"),
                        ],
                        default="generating",
                        max_length=20,
                    ),
                ),
                ("weighting_variants", models.JSONField(blank=True, default=list)),
                ("target_comparisons_per_user", models.PositiveIntegerField(default=20)),
                ("prescreen_floor_score", models.PositiveIntegerField(default=60)),
                ("operator_approved_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("applied_at", models.DateTimeField(blank=True, null=True)),
                ("metadata", models.JSONField(blank=True, default=dict)),
                (
                    "context_profile",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="trainer_sessions",
                        to="context_profiles.contextprofile",
                    ),
                ),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="created_trainer_sessions",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "operator_approved_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="approved_trainer_sessions",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="trainer_sessions",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="TrainerComparison",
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
                ("contact_ref", models.JSONField(blank=True, default=dict)),
                ("candidate_a", models.JSONField(blank=True, default=dict)),
                ("candidate_b", models.JSONField(blank=True, default=dict)),
                ("presentation_order_swapped", models.BooleanField(default=False)),
                (
                    "choice",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("a", "Candidate A"),
                            ("b", "Candidate B"),
                            ("neither", "Neither"),
                        ],
                        max_length=10,
                        null=True,
                    ),
                ),
                ("edit_text", models.TextField(blank=True)),
                ("judge_prescreen", models.JSONField(blank=True, default=dict)),
                (
                    "prescreen_status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("passed", "Passed"),
                            ("failed", "Failed"),
                            ("excluded", "Excluded"),
                        ],
                        default="pending",
                        max_length=20,
                    ),
                ),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "assigned_to",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="trainer_comparisons",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="trainer_comparisons",
                        to="users.organization",
                    ),
                ),
                (
                    "session",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="comparisons",
                        to="trainer.trainersession",
                    ),
                ),
            ],
            options={
                "ordering": ["created_at"],
            },
        ),
        migrations.AddIndex(
            model_name="trainersession",
            index=models.Index(
                fields=["organization", "status"],
                name="trainer_session_org_status_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="trainersession",
            index=models.Index(
                fields=["organization", "context_profile"],
                name="trn_session_org_profile_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="trainercomparison",
            index=models.Index(
                fields=["organization", "session"],
                name="trn_pair_org_session_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="trainercomparison",
            index=models.Index(
                fields=["session", "assigned_to"],
                name="trn_pair_session_user_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="trainercomparison",
            index=models.Index(
                fields=["session", "prescreen_status"],
                name="trn_pair_session_screen_idx",
            ),
        ),
    ]
