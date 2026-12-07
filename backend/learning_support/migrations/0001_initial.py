"""Initial schema for the learning substrate.

Rebased onto ``users.0001_initial``. The source's equivalent history lives in
``ai_learning`` migrations 0001–0010 (the four tables here were created across
several of them, alongside a dozen tables this slice does not carry), so a fresh
single initial is the honest shape for a new product rather than a replay of
history whose intermediate states referenced apps that do not exist here.
"""

from __future__ import annotations

import decimal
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
            name="ContentEdit",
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
                ("sequence_id", models.UUIDField(blank=True, db_index=True, null=True)),
                ("step_id", models.UUIDField(blank=True, null=True)),
                ("content_proposal_id", models.UUIDField(blank=True, null=True)),
                ("original_subject", models.CharField(blank=True, max_length=500)),
                ("original_body", models.TextField()),
                ("edited_subject", models.CharField(blank=True, max_length=500)),
                ("edited_body", models.TextField()),
                (
                    "edit_type",
                    models.CharField(
                        choices=[
                            ("subject_change", "Subject Line Changed"),
                            ("body_change", "Body Changed"),
                            ("tone_adjustment", "Tone Adjusted"),
                            ("length_adjustment", "Length Adjusted"),
                            ("personalization_added", "Personalization Added"),
                            ("personalization_removed", "Personalization Removed"),
                            ("cta_changed", "CTA Changed"),
                            ("full_rewrite", "Full Rewrite"),
                            ("minor_tweak", "Minor Tweak"),
                        ],
                        max_length=50,
                    ),
                ),
                (
                    "edit_magnitude",
                    models.DecimalField(
                        decimal_places=4, default=decimal.Decimal("0.0"), max_digits=5
                    ),
                ),
                ("word_count_delta", models.IntegerField(default=0)),
                ("character_count_delta", models.IntegerField(default=0)),
                ("ai_detected_changes", models.JSONField(default=list)),
                ("ai_inferred_preference", models.JSONField(default=dict)),
                ("is_processed", models.BooleanField(default=False)),
                ("processed_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                (
                    "edited_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="content_edits",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="content_edits",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "verbose_name": "Content Edit",
                "verbose_name_plural": "Content Edits",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="AIPreference",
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
                ("sequence_id", models.UUIDField(blank=True, db_index=True, null=True)),
                (
                    "category",
                    models.CharField(
                        choices=[
                            ("tone", "Tone & Voice"),
                            ("length", "Content Length"),
                            ("structure", "Email Structure"),
                            ("personalization", "Personalization Style"),
                            ("cta", "Call-to-Action Style"),
                            ("subject_line", "Subject Line Style"),
                            ("opening", "Opening Approach"),
                            ("closing", "Closing Approach"),
                        ],
                        max_length=50,
                    ),
                ),
                ("preference_key", models.CharField(max_length=100)),
                ("preference_value", models.JSONField(default=dict)),
                ("description", models.TextField(blank=True)),
                (
                    "confidence_level",
                    models.CharField(
                        choices=[
                            ("low", "Low (< 5 samples)"),
                            ("medium", "Medium (5-20 samples)"),
                            ("high", "High (20+ samples)"),
                        ],
                        default="low",
                        max_length=20,
                    ),
                ),
                (
                    "confidence_score",
                    models.DecimalField(
                        decimal_places=4, default=decimal.Decimal("0.0"), max_digits=5
                    ),
                ),
                ("sample_count", models.PositiveIntegerField(default=0)),
                ("last_updated_from_learning", models.DateTimeField(blank=True, null=True)),
                ("is_user_confirmed", models.BooleanField(default=False)),
                ("is_user_rejected", models.BooleanField(default=False)),
                ("user_override_note", models.TextField(blank=True)),
                ("is_active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="ai_preferences",
                        to="users.organization",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="ai_learning_preferences",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "verbose_name": "AI Preference",
                "verbose_name_plural": "AI Preferences",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="PreferenceLearningEvent",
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
                    "event_type",
                    models.CharField(
                        choices=[
                            ("created", "Preference Created"),
                            ("updated", "Preference Updated"),
                            ("confidence_increased", "Confidence Increased"),
                            ("confidence_decreased", "Confidence Decreased"),
                            ("user_confirmed", "User Confirmed"),
                            ("user_rejected", "User Rejected"),
                            ("deactivated", "Preference Deactivated"),
                        ],
                        max_length=50,
                    ),
                ),
                ("previous_value", models.JSONField(blank=True, null=True)),
                ("new_value", models.JSONField(blank=True, null=True)),
                (
                    "previous_confidence",
                    models.DecimalField(blank=True, decimal_places=4, max_digits=5, null=True),
                ),
                (
                    "new_confidence",
                    models.DecimalField(blank=True, decimal_places=4, max_digits=5, null=True),
                ),
                ("reasoning", models.TextField(blank=True)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="preference_learning_events",
                        to="users.organization",
                    ),
                ),
                (
                    "preference",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="learning_events",
                        to="learning_support.aipreference",
                    ),
                ),
                (
                    "triggered_by_edit",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        to="learning_support.contentedit",
                    ),
                ),
                (
                    "triggered_by_user",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "verbose_name": "Preference Learning Event",
                "verbose_name_plural": "Preference Learning Events",
                "ordering": ["-created_at"],
            },
        ),
        migrations.AddConstraint(
            model_name="aipreference",
            constraint=models.UniqueConstraint(
                fields=("organization", "sequence_id", "user", "category", "preference_key"),
                name="uniq_ai_preference_scope_key",
            ),
        ),
        migrations.AddIndex(
            model_name="aipreference",
            index=models.Index(
                fields=["organization", "category"], name="ls_aipref_org_category_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="aipreference",
            index=models.Index(
                fields=["organization", "sequence_id"], name="ls_aipref_org_sequence_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="aipreference",
            index=models.Index(fields=["organization", "user"], name="ls_aipref_org_user_idx"),
        ),
        migrations.AddIndex(
            model_name="aipreference",
            index=models.Index(fields=["confidence_level"], name="ls_aipref_confidence_idx"),
        ),
        migrations.AddIndex(
            model_name="aipreference",
            index=models.Index(fields=["is_active"], name="ls_aipref_active_idx"),
        ),
        migrations.AddIndex(
            model_name="contentedit",
            index=models.Index(
                fields=["organization", "created_at"], name="ls_contentedit_org_created_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="contentedit",
            index=models.Index(
                fields=["sequence_id", "created_at"], name="ls_contentedit_seq_created_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="contentedit",
            index=models.Index(
                fields=["edited_by", "created_at"], name="ls_contentedit_editor_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="contentedit",
            index=models.Index(fields=["edit_type"], name="ls_contentedit_type_idx"),
        ),
        migrations.AddIndex(
            model_name="contentedit",
            index=models.Index(fields=["is_processed"], name="ls_contentedit_processed_idx"),
        ),
        migrations.AddIndex(
            model_name="preferencelearningevent",
            index=models.Index(
                fields=["organization", "created_at"], name="ls_prefevent_org_created_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="preferencelearningevent",
            index=models.Index(
                fields=["preference", "created_at"], name="ls_prefevent_pref_created_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="preferencelearningevent",
            index=models.Index(fields=["event_type"], name="ls_prefevent_type_idx"),
        ),
    ]
