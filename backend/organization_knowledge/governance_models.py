"""Durable access-policy and identity-governance state."""

from __future__ import annotations

from django.contrib.postgres.indexes import GinIndex
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from core.models import TimestampedModel

from .models import (
    ImmutableKnowledgeRecord,
    KnowledgeMutationError,
)


class KnowledgeAccessPolicy(ImmutableKnowledgeRecord):
    """Versioned provider-neutral access policy inherited by accepted revisions."""

    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_access_policies",
    )
    policy_ref = models.CharField(max_length=255)
    version = models.PositiveIntegerField()
    required_grants = models.JSONField(default=list)
    authority_key = models.CharField(max_length=120)
    authority_receipt_ref = models.CharField(max_length=512)
    parent_policy = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="child_policies",
    )
    policy_hash = models.CharField(max_length=64)
    request_hash = models.CharField(max_length=64)
    idempotency_key = models.CharField(max_length=255)

    class Meta:
        ordering = ["policy_ref", "version", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "policy_ref", "version"],
                name="org_knowledge_access_policy_version_uniq",
            ),
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"],
                name="org_knowledge_access_policy_idempotency_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "policy_ref", "-version"]),
        ]

    def clean(self):
        if (
            self.parent_policy_id
            and self.organization_id
            and self.parent_policy.organization_id != self.organization_id
        ):
            raise ValidationError(
                {"parent_policy": "parent policy and policy organizations must match"}
            )

    def save(self, *args, **kwargs):
        self.required_grants = sorted(
            {
                str(value).strip()
                for value in self.required_grants
                if str(value).strip()
            }
        )
        self.full_clean()
        return super().save(*args, **kwargs)


class KnowledgeAccessGrantAssignment(TimestampedModel):
    """Current member grant state backed by an immutable decision receipt."""

    all_objects = models.Manager()

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        REVOKED = "revoked", "Revoked"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_access_grant_assignments",
    )
    membership = models.ForeignKey(
        "users.Membership",
        on_delete=models.PROTECT,
        related_name="knowledge_access_grant_assignments",
    )
    grant_key = models.CharField(max_length=255)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ACTIVE,
        db_index=True,
    )
    version = models.PositiveIntegerField()
    latest_receipt = models.ForeignKey(
        "organization_knowledge.KnowledgeAccessReceipt",
        on_delete=models.PROTECT,
        related_name="current_grant_assignments",
    )

    class Meta:
        ordering = ["membership_id", "grant_key", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "membership", "grant_key"],
                name="ok_access_grant_assignment_uniq",
            ),
            models.CheckConstraint(
                condition=~Q(grant_key=""),
                name="ok_access_grant_key_nonempty",
            ),
            models.CheckConstraint(
                condition=Q(version__gte=1),
                name="ok_access_grant_version_positive",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "membership", "status"],
                name="ok_access_member_state_idx",
            ),
            models.Index(
                fields=["organization", "grant_key", "status"],
                name="ok_access_grant_state_idx",
            ),
        ]

    def clean(self):
        errors = {}
        if (
            self.membership_id
            and self.organization_id
            and self.membership.organization_id != self.organization_id
        ):
            errors["membership"] = "membership and assignment organizations must match"
        elif (
            self.membership_id
            and self.status == self.Status.ACTIVE
            and not self.membership.is_active
        ):
            errors["membership"] = "active assignment requires an active membership"
        if (
            self.latest_receipt_id
            and self.organization_id
            and self.latest_receipt.organization_id != self.organization_id
        ):
            errors["latest_receipt"] = "receipt and assignment organizations must match"
        if not str(self.grant_key or "").strip():
            errors["grant_key"] = "must contain a non-whitespace value"
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.grant_key = str(self.grant_key or "").strip()
        self.full_clean()
        return super().save(*args, **kwargs)


class KnowledgeIdentityProjection(TimestampedModel):
    """Current reversible projection for one authority-qualified subject."""

    all_objects = models.Manager()

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        MERGED = "merged", "Merged"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_identity_projections",
    )
    object_type = models.CharField(max_length=120)
    canonical_id = models.CharField(max_length=512)
    authority = models.JSONField(default=dict)
    identifiers = models.JSONField(default=dict)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ACTIVE,
        db_index=True,
    )
    merged_into = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="merged_sources",
    )
    current_revision_id = models.UUIDField(null=True, blank=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "object_type", "canonical_id", "authority"],
                name="ok_identity_subject_auth_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "object_type", "status"],
                name="ok_identity_state_idx",
            ),
            GinIndex(
                fields=["identifiers"],
                name="ok_identity_identifiers_gin",
            ),
        ]

    def clean(self):
        if (
            self.merged_into_id
            and self.organization_id
            and self.merged_into.organization_id != self.organization_id
        ):
            raise ValidationError(
                {"merged_into": "identity projections must share an organization"}
            )
        if self.status == self.Status.ACTIVE and self.merged_into_id:
            raise ValidationError(
                {"merged_into": "active identity cannot point to a merge target"}
            )
        if self.status == self.Status.MERGED and not self.merged_into_id:
            raise ValidationError({"merged_into": "merged identity requires a target"})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise KnowledgeMutationError(
            "Identity projections are revised, never hard-deleted"
        )


class KnowledgeIdentityRevision(ImmutableKnowledgeRecord):
    """Append-only resolution, merge, split, and reversal lineage event."""

    all_objects = models.Manager()

    class EventType(models.TextChoices):
        RESOLVED = "resolved", "Resolved"
        MERGED = "merged", "Merged"
        SPLIT = "split", "Split"
        REVERSED = "reversed", "Reversed"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_identity_revisions",
    )
    event_type = models.CharField(max_length=20, choices=EventType.choices)
    object_type = models.CharField(max_length=120)
    before_subjects = models.JSONField(default=list, blank=True)
    after_subjects = models.JSONField(default=list, blank=True)
    decision_authority = models.JSONField(default=dict)
    decision_receipt_ref = models.CharField(max_length=512)
    evidence_refs = models.JSONField(default=list, blank=True)
    effective_at = models.DateTimeField()
    reversible = models.BooleanField(default=True)
    reversal_of = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reversals",
    )
    resolver = models.JSONField(default=dict)
    request_hash = models.CharField(max_length=64)
    idempotency_key = models.CharField(max_length=255)

    class Meta:
        ordering = ["effective_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"],
                name="org_knowledge_identity_revision_idempotency_uniq",
            ),
            models.CheckConstraint(
                condition=Q(reversible=True),
                name="org_knowledge_identity_revision_reversible",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "object_type", "effective_at"]),
        ]

    def clean(self):
        if (
            self.reversal_of_id
            and self.organization_id
            and self.reversal_of.organization_id != self.organization_id
        ):
            raise ValidationError(
                {"reversal_of": "reversal lineage must share an organization"}
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)



class KnowledgeOutcomeObservation(ImmutableKnowledgeRecord):
    """Persistent outcome observation; it can never activate accepted knowledge."""

    all_objects = models.Manager()
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_outcome_observations",
    )
    observer_key = models.CharField(max_length=120)
    observer_version = models.CharField(max_length=40)
    authoritative_ledger = models.CharField(max_length=120)
    authoritative_outcome_ref = models.CharField(max_length=512)
    subject = models.JSONField(default=dict)
    observation_kind = models.CharField(max_length=120, blank=True)
    execution = models.JSONField(default=dict)
    correlation_id = models.CharField(max_length=255, blank=True)
    causation_id = models.CharField(max_length=255, blank=True)
    action_receipt_ref = models.CharField(max_length=512, blank=True)
    context_receipt_ref = models.CharField(max_length=512, blank=True)
    occurred_at = models.DateTimeField()
    observed_at = models.DateTimeField(null=True, blank=True)
    evidence_refs = models.JSONField(default=list, blank=True)
    payload = models.JSONField(default=dict)
    payload_hash = models.CharField(max_length=64)
    request_hash = models.CharField(max_length=64)
    idempotency_key = models.CharField(max_length=255)
    activates_knowledge = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"],
                name="org_knowledge_outcome_idempotency_uniq",
            ),
            models.CheckConstraint(
                condition=Q(activates_knowledge=False),
                name="org_knowledge_outcome_never_activates",
            ),
        ]


class KnowledgeEffectLedgerEntry(ImmutableKnowledgeRecord):
    """One governed action's recorded effect, citable by claims.

    Ruling 2 (2026-09-27): the action itself is not knowledge and never becomes
    a graph node. This row is the claim-citable projection of
    :class:`KnowledgeOutcomeObservation` beside the graph. It is NOT
    ``task_outbox.effect_ledger`` -- that module remains the sole effect-once
    substrate (reserve/receipt/replay). This entry reserves nothing, replays
    nothing, and is never a second uniqueness authority; its idempotency is a
    child of ``observe_outcome``'s existing ``(organization, idempotency_key)``
    constraint, written in the same transaction and RLS bind.
    """

    all_objects = models.Manager()
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_effect_ledger_entries",
    )
    source_observation = models.ForeignKey(
        KnowledgeOutcomeObservation,
        on_delete=models.CASCADE,
        related_name="effect_ledger_entries",
    )
    label = models.CharField(max_length=160)
    effect = models.CharField(max_length=512)
    status = models.CharField(max_length=64)
    mode = models.CharField(max_length=64)
    actor_ref = models.CharField(max_length=255)
    receipt_ref = models.CharField(max_length=512)
    context_receipt_ref = models.CharField(max_length=512, blank=True)
    subject_ref = models.CharField(max_length=512)
    occurred_at = models.DateTimeField()
    payload = models.JSONField(default=dict)
    payload_hash = models.CharField(max_length=64)
    idempotency_key = models.CharField(max_length=255)

    class Meta:
        ordering = ["-occurred_at", "-created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"],
                name="org_knowledge_effect_idempotency_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "receipt_ref"],
                name="ok_effect_receipt_idx",
            ),
            models.Index(
                fields=["organization", "occurred_at"],
                name="ok_effect_occurred_idx",
            ),
        ]

__all__ = [
    "KnowledgeAccessGrantAssignment",
    "KnowledgeAccessPolicy",
    "KnowledgeEffectLedgerEntry",
    "KnowledgeIdentityProjection",
    "KnowledgeIdentityRevision",
    "KnowledgeOutcomeObservation",
]
