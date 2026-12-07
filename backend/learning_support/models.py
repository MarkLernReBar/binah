"""The learning substrate the AI Trainer calibrates, and the training data it reads.

Extracted from ``backend/ai_learning/models.py`` in the source tree, narrowed to
the three tables the trainer loop actually touches.

WHAT IS PORTED, AND WHY EACH ONE
--------------------------------
``AIPreference``
    The learned writing preferences. ``trainer.apply`` reads these to nudge
    data-source weights when it applies a session's winning variant, so a
    trainer slice without this table cannot apply anything.

``ContentEdit``
    The immutable before/after record of one operator decision. ``trainer.ingestion``
    writes one per decided comparison; it is the only durable trace that a human
    preferred candidate A over B.

``PreferenceLearningEvent``
    The audit trail of what the learning pass inferred from each edit.

WHAT THE TRAINER CALIBRATES, AND WHY IT IS NOT HERE
--------------------------------------------------
In the source tree trainer calibration is written onto
``context_profiles.ContextProfile`` (``source_overrides["data_source_weights"]``,
``source_overrides["trainer_calibration"]``, ``source_overrides["trainer_review_status"]``,
and the append-only ``metadata["trainer_audit_log"]``).

``context_profiles`` is its own Binah extraction root and already exists in this
tree, so the trainer points at ``context_profiles.ContextProfile`` directly —
exactly as the source does. This app deliberately does NOT define a second
"calibrated thing": a shadow copy would mean the trainer calibrates an object the
generation path never reads, which is a worse defect than a missing feature.

DELIBERATELY NOT PORTED (source columns that reference roots outside this slice)
-------------------------------------------------------------------------------
``AIPreference.sequence`` / ``ContentEdit.sequence`` / ``.step`` /
``.content_proposal`` are foreign keys into the source's ``sequences`` app. They
are kept here as NULLABLE UUID SOFT REFERENCES, because a real FK would make
this app's migrations depend on a root this slice does not own. Resolution of
"which sequence is the calibration anchor" goes through the registered resolver
in :mod:`learning_support.sequences`; unregistered, ingestion refuses explicitly
rather than inventing an anchor.

``ModelUpdateLog``, ``BucketReviewFeedback``, ``MessagingCategory``,
``MessagingPattern``, ``ContentNode``/``ContentEdge``, ``UserSemanticField``,
``DataIngestionLog``, the Gong transcript tables and the sequence-builder
tables are all outside the trainer's dependency set and are not copied.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models


class AIPreference(models.Model):
    """Tracks inferred writing preferences from user behaviour.

    Scope is expressed by the nullable ``sequence_id`` / ``user`` pair: org-wide
    (both null), sequence-specific, or user-specific. That triple is also the
    uniqueness key, which is what makes re-learning one key UPDATes rather than
    duplicate rows.
    """

    PREFERENCE_CATEGORIES = [
        ("tone", "Tone & Voice"),
        ("length", "Content Length"),
        ("structure", "Email Structure"),
        ("personalization", "Personalization Style"),
        ("cta", "Call-to-Action Style"),
        ("subject_line", "Subject Line Style"),
        ("opening", "Opening Approach"),
        ("closing", "Closing Approach"),
    ]

    CONFIDENCE_LEVELS = [
        ("low", "Low (< 5 samples)"),
        ("medium", "Medium (5-20 samples)"),
        ("high", "High (20+ samples)"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "users.Organization", on_delete=models.CASCADE, related_name="ai_preferences"
    )

    #: Soft reference into the sequences root; see the module docstring.
    sequence_id = models.UUIDField(null=True, blank=True, db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="ai_learning_preferences",
    )

    category = models.CharField(max_length=50, choices=PREFERENCE_CATEGORIES)
    preference_key = models.CharField(max_length=100)
    preference_value = models.JSONField(default=dict)
    description = models.TextField(blank=True)

    confidence_level = models.CharField(max_length=20, choices=CONFIDENCE_LEVELS, default="low")
    confidence_score = models.DecimalField(max_digits=5, decimal_places=4, default=Decimal("0.0"))
    sample_count = models.PositiveIntegerField(default=0)
    last_updated_from_learning = models.DateTimeField(null=True, blank=True)

    is_user_confirmed = models.BooleanField(default=False)
    is_user_rejected = models.BooleanField(default=False)
    user_override_note = models.TextField(blank=True)

    is_active = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "AI Preference"
        verbose_name_plural = "AI Preferences"
        indexes = [
            models.Index(fields=["organization", "category"], name="ls_aipref_org_category_idx"),
            models.Index(fields=["organization", "sequence_id"], name="ls_aipref_org_sequence_idx"),
            models.Index(fields=["organization", "user"], name="ls_aipref_org_user_idx"),
            models.Index(fields=["confidence_level"], name="ls_aipref_confidence_idx"),
            models.Index(fields=["is_active"], name="ls_aipref_active_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "sequence_id", "user", "category", "preference_key"],
                name="uniq_ai_preference_scope_key",
            )
        ]

    def __str__(self) -> str:
        if not self.sequence_id and not self.user_id:
            scope = "Org"
        elif self.sequence_id:
            scope = f"Seq:{self.sequence_id}"
        else:
            scope = f"User:{self.user_id}"
        return f"{scope} - {self.category}: {self.preference_key}"

    def update_confidence(self) -> None:
        """Set the confidence LEVEL from the sample count (score is set by the learner)."""
        if self.sample_count >= 20:
            self.confidence_level = "high"
        elif self.sample_count >= 5:
            self.confidence_level = "medium"
        else:
            self.confidence_level = "low"


class ContentEdit(models.Model):
    """Immutable record of one edit a human made to AI-generated content.

    Used as training data for preference inference. ``ai_inferred_preference``
    is where the trainer stamps its provenance
    (``{"source": "trainer_pairwise", "trainer_comparison_id": ...}``), which is
    also the idempotency key ingestion checks before writing a second row for
    the same comparison.
    """

    EDIT_TYPES = [
        ("subject_change", "Subject Line Changed"),
        ("body_change", "Body Changed"),
        ("tone_adjustment", "Tone Adjusted"),
        ("length_adjustment", "Length Adjusted"),
        ("personalization_added", "Personalization Added"),
        ("personalization_removed", "Personalization Removed"),
        ("cta_changed", "CTA Changed"),
        ("full_rewrite", "Full Rewrite"),
        ("minor_tweak", "Minor Tweak"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "users.Organization", on_delete=models.CASCADE, related_name="content_edits"
    )

    #: Soft references into the sequences root; see the module docstring.
    sequence_id = models.UUIDField(null=True, blank=True, db_index=True)
    step_id = models.UUIDField(null=True, blank=True)
    content_proposal_id = models.UUIDField(null=True, blank=True)

    edited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="content_edits",
    )

    original_subject = models.CharField(max_length=500, blank=True)
    original_body = models.TextField()
    edited_subject = models.CharField(max_length=500, blank=True)
    edited_body = models.TextField()

    edit_type = models.CharField(max_length=50, choices=EDIT_TYPES)
    edit_magnitude = models.DecimalField(max_digits=5, decimal_places=4, default=Decimal("0.0"))
    word_count_delta = models.IntegerField(default=0)
    character_count_delta = models.IntegerField(default=0)

    ai_detected_changes = models.JSONField(default=list)
    ai_inferred_preference = models.JSONField(default=dict)

    is_processed = models.BooleanField(default=False)
    processed_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Content Edit"
        verbose_name_plural = "Content Edits"
        indexes = [
            models.Index(fields=["organization", "created_at"], name="ls_contentedit_org_created_idx"),
            models.Index(fields=["sequence_id", "created_at"], name="ls_contentedit_seq_created_idx"),
            models.Index(fields=["edited_by", "created_at"], name="ls_contentedit_editor_idx"),
            models.Index(fields=["edit_type"], name="ls_contentedit_type_idx"),
            models.Index(fields=["is_processed"], name="ls_contentedit_processed_idx"),
        ]

    def __str__(self) -> str:
        return f"Edit by {self.edited_by_id} on {self.sequence_id} ({self.edit_type})"

    def calculate_edit_metrics(self) -> None:
        """Compute magnitude and word/character deltas from the two snapshots."""
        original_words = len(self.original_body.split())
        edited_words = len(self.edited_body.split())
        self.word_count_delta = edited_words - original_words
        self.character_count_delta = len(self.edited_body) - len(self.original_body)

        if not self.original_body:
            self.edit_magnitude = Decimal("1.0")
            return

        max_len = max(len(self.original_body), len(self.edited_body))
        if max_len == 0:
            self.edit_magnitude = Decimal("0.0")
            return

        diff_count = abs(len(self.edited_body) - len(self.original_body))
        common_len = min(len(self.original_body), len(self.edited_body))
        char_diffs = sum(
            1 for i in range(common_len) if self.original_body[i] != self.edited_body[i]
        )
        total_diff = diff_count + char_diffs
        self.edit_magnitude = Decimal(str(min(1.0, total_diff / max_len)))

    def determine_edit_type(self) -> None:
        """Classify the edit from the snapshots and the computed deltas."""
        subject_changed = self.original_subject != self.edited_subject
        body_changed = self.original_body != self.edited_body

        if not body_changed and subject_changed:
            self.edit_type = "subject_change"
        elif abs(self.word_count_delta) > len(self.original_body.split()) * 0.5:
            self.edit_type = "full_rewrite"
        elif self.word_count_delta > 10:
            self.edit_type = "length_adjustment"
        elif self.word_count_delta < -10:
            self.edit_type = "length_adjustment"
        elif self.edit_magnitude < Decimal("0.1"):
            self.edit_type = "minor_tweak"
        else:
            self.edit_type = "body_change"


class PreferenceLearningEvent(models.Model):
    """Log of when the system learned or updated a preference.

    Provides the transparency and audit trail the source attaches to every
    inference, so an operator can see WHY a preference exists.
    """

    EVENT_TYPES = [
        ("created", "Preference Created"),
        ("updated", "Preference Updated"),
        ("confidence_increased", "Confidence Increased"),
        ("confidence_decreased", "Confidence Decreased"),
        ("user_confirmed", "User Confirmed"),
        ("user_rejected", "User Rejected"),
        ("deactivated", "Preference Deactivated"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="preference_learning_events",
    )

    preference = models.ForeignKey(
        AIPreference, on_delete=models.CASCADE, related_name="learning_events"
    )

    event_type = models.CharField(max_length=50, choices=EVENT_TYPES)

    triggered_by_edit = models.ForeignKey(
        ContentEdit, on_delete=models.SET_NULL, null=True, blank=True
    )
    triggered_by_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )

    previous_value = models.JSONField(null=True, blank=True)
    new_value = models.JSONField(null=True, blank=True)
    previous_confidence = models.DecimalField(max_digits=5, decimal_places=4, null=True, blank=True)
    new_confidence = models.DecimalField(max_digits=5, decimal_places=4, null=True, blank=True)

    reasoning = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Preference Learning Event"
        verbose_name_plural = "Preference Learning Events"
        indexes = [
            models.Index(fields=["organization", "created_at"], name="ls_prefevent_org_created_idx"),
            models.Index(fields=["preference", "created_at"], name="ls_prefevent_pref_created_idx"),
            models.Index(fields=["event_type"], name="ls_prefevent_type_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.event_type} - {self.preference_id}"
