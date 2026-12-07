"""Trainer sessions and the pairwise comparisons they are decided by.

Ported from ``backend/trainer/models.py``. Two tables, two jobs:

``TrainerSession``
    One calibration round against one target profile: which weighting variants
    are on the table, what pre-screen floor applies, whether an operator has
    approved it for client review, and what happened in the end.

``TrainerComparison``
    One A/B decision assigned to one person. The candidates are stored whole
    (``candidate_a`` / ``candidate_b`` JSON), so a decision is reproducible after
    the generator that produced them has moved on. ``presentation_order_swapped``
    records that the pair was shown reversed, which is what lets the tally
    attribute a win to the candidate the operator actually saw.

THE PROFILE REFERENCE IS THE SOURCE'S
The calibrated object is ``context_profiles.ContextProfile`` — the same app, the
same field name, the same ``related_name``. The source's trainer and Binah's
trainer therefore read and write the identical row shape
(``source_overrides``, ``metadata``, ``name``, ``slug``), which is what lets every
module below this one be a verbatim port. Moreover it is the row the generation
path actually consumes via ``trainer.weights``, so a calibration applied here is
the calibration the product uses.
"""

from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models


class TrainerSession(models.Model):
    class Purpose(models.TextChoices):
        INITIAL_CALIBRATION = "initial_calibration", "Initial calibration"
        RECENTERING = "recentering", "Re-centering"

    class Status(models.TextChoices):
        GENERATING = "generating", "Generating"
        PRESCREENING = "prescreening", "Pre-screening"
        READY = "ready", "Ready"
        IN_PROGRESS = "in_progress", "In progress"
        COMPLETED = "completed", "Completed"
        APPLIED = "applied", "Applied"
        DISCARDED = "discarded", "Discarded"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="trainer_sessions",
    )
    context_profile = models.ForeignKey(
        "context_profiles.ContextProfile",
        on_delete=models.CASCADE,
        related_name="trainer_sessions",
    )
    purpose = models.CharField(
        max_length=32,
        choices=Purpose.choices,
        default=Purpose.INITIAL_CALIBRATION,
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.GENERATING,
    )
    weighting_variants = models.JSONField(default=list, blank=True)
    target_comparisons_per_user = models.PositiveIntegerField(default=20)
    prescreen_floor_score = models.PositiveIntegerField(default=60)
    operator_approved_at = models.DateTimeField(null=True, blank=True)
    operator_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_trainer_sessions",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_trainer_sessions",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    applied_at = models.DateTimeField(null=True, blank=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["organization", "status"], name="trainer_session_org_status_idx"),
            models.Index(
                fields=["organization", "context_profile"],
                name="trn_session_org_profile_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.organization.slug} trainer {self.id} ({self.status})"


class TrainerComparison(models.Model):
    class Choice(models.TextChoices):
        A = "a", "Candidate A"
        B = "b", "Candidate B"
        NEITHER = "neither", "Neither"

    class PrescreenStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        PASSED = "passed", "Passed"
        FAILED = "failed", "Failed"
        EXCLUDED = "excluded", "Excluded"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="trainer_comparisons",
    )
    session = models.ForeignKey(
        TrainerSession,
        on_delete=models.CASCADE,
        related_name="comparisons",
    )
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="trainer_comparisons",
    )
    contact_ref = models.JSONField(default=dict, blank=True)
    candidate_a = models.JSONField(default=dict, blank=True)
    candidate_b = models.JSONField(default=dict, blank=True)
    presentation_order_swapped = models.BooleanField(default=False)
    choice = models.CharField(max_length=10, choices=Choice.choices, null=True, blank=True)
    edit_text = models.TextField(blank=True)
    judge_prescreen = models.JSONField(default=dict, blank=True)
    prescreen_status = models.CharField(
        max_length=20,
        choices=PrescreenStatus.choices,
        default=PrescreenStatus.PENDING,
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["organization", "session"], name="trn_pair_org_session_idx"),
            models.Index(fields=["session", "assigned_to"], name="trn_pair_session_user_idx"),
            models.Index(
                fields=["session", "prescreen_status"],
                name="trn_pair_session_screen_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"comparison {self.id} ({self.prescreen_status})"
