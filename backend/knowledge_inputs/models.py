"""Organization-bound binding declarations and their submission ledger.

Three tables, three jobs:

``KnowledgeInputBinding`` / ``KnowledgeOutputBinding``
    One row per DECISION about what a client surface may submit or read in one
    organization. ``(organization, binding_key, revision)`` is unique, so a
    declaration appends a revision and a revocation appends the next one: the
    history of who widened or narrowed a surface is readable rather than
    overwritten. ``status`` on the newest revision is the current authority.

``KnowledgeInputEvent``
    The ledger of submissions this boundary delivered, keyed by
    ``(organization, idempotency_key)`` so a retry lands once. The row carries the
    canonical intake identities the store returned (``revision_id`` and, when a
    claim type was declared, the candidate hash). It is evidence of what was
    submitted, never a projection: nothing here is resolvable as knowledge.

Every model carries ``organization`` and therefore inherits the scoped
``objects``/``all_objects`` pair from ``tenancy.scoping``; the RLS policy is
installed by this app's migration. No model here points at an Organization
Knowledge table -- the binding names registry keys, which is what lets this app
be installed and tested while the knowledge app is mid-extraction.
"""

from __future__ import annotations

from django.db import models

from core.models import TimestampedModel


class KnowledgeBindingStatus(models.TextChoices):
    ACTIVE = "active", "Active"
    REVOKED = "revoked", "Revoked"


class KnowledgeBindingRecord(TimestampedModel):
    """Shared shape of one binding decision revision."""

    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="%(class)s_set",
    )
    surface_key = models.CharField(max_length=120)
    binding_key = models.CharField(max_length=120)
    revision = models.PositiveIntegerField()
    contract_version = models.CharField(max_length=8)
    status = models.CharField(
        max_length=16,
        choices=KnowledgeBindingStatus.choices,
        default=KnowledgeBindingStatus.ACTIVE,
        db_index=True,
    )
    decided_by = models.CharField(max_length=255)
    decision_receipt_ref = models.CharField(max_length=255)
    decision_reason = models.CharField(max_length=512, blank=True, default="")

    class Meta:
        abstract = True

    def __str__(self) -> str:
        return f"{self.binding_key} r{self.revision} ({self.status})"


class KnowledgeInputBinding(KnowledgeBindingRecord):
    """What one client surface may submit, in one organization."""

    provider_keys = models.JSONField(default=list)
    object_types = models.JSONField(default=list)
    claim_types = models.JSONField(default=list)

    class Meta:
        db_table = "knowledge_inputs_input_binding"
        ordering = ["binding_key", "-revision", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "binding_key", "revision"],
                name="ki_in_binding_revision_uniq",
            ),
            models.CheckConstraint(
                condition=models.Q(revision__gte=1),
                name="ki_in_binding_revision_pos",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "surface_key", "-revision"],
                name="ki_in_binding_surface_idx",
            ),
        ]


class KnowledgeOutputBinding(KnowledgeBindingRecord):
    """What one client surface may read back, in one organization."""

    output_kinds = models.JSONField(default=list)
    object_types = models.JSONField(default=list)
    claim_types = models.JSONField(default=list)
    relationship_types = models.JSONField(default=list, blank=True)
    grounding_provider_keys = models.JSONField(default=list, blank=True)

    class Meta:
        db_table = "knowledge_inputs_output_binding"
        ordering = ["binding_key", "-revision", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "binding_key", "revision"],
                name="ki_out_binding_revision_uniq",
            ),
            models.CheckConstraint(
                condition=models.Q(revision__gte=1),
                name="ki_out_binding_revision_pos",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "surface_key", "-revision"],
                name="ki_out_binding_surface_idx",
            ),
        ]


class KnowledgeInputEvent(TimestampedModel):
    """One delivered submission; append-only, idempotent per organization."""

    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_input_events",
    )
    binding = models.ForeignKey(
        KnowledgeInputBinding,
        on_delete=models.PROTECT,
        related_name="events",
    )
    provider_key = models.CharField(max_length=120)
    object_type = models.CharField(max_length=120)
    claim_type = models.CharField(max_length=120, blank=True, default="")
    source_ref = models.CharField(max_length=512)
    payload_hash = models.CharField(max_length=64)
    idempotency_key = models.CharField(max_length=255)
    observed_at = models.DateTimeField()
    submitted_by = models.CharField(max_length=255)
    request_id = models.CharField(max_length=255)
    canonical_refs = models.JSONField(default=dict)

    class Meta:
        db_table = "knowledge_inputs_input_event"
        ordering = ["-created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"],
                name="ki_in_event_idem_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "provider_key", "object_type"],
                name="ki_in_event_source_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.provider_key}:{self.source_ref}"


__all__ = [
    "KnowledgeBindingRecord",
    "KnowledgeBindingStatus",
    "KnowledgeInputBinding",
    "KnowledgeInputEvent",
    "KnowledgeOutputBinding",
]
