"""Tenant-safe storage records for the Organization Knowledge service.

The storage layer deliberately contains no provider, module, engine, or agent
imports.  Source systems remain authoritative; these rows retain an
organization-scoped, evidence-backed representation and its immutable history.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex
from django.core.exceptions import ValidationError
from django.db import models, router, transaction
from django.db.models import Q
from django.db.models.lookups import GreaterThan, LessThanOrEqual
from django.utils import timezone

from core.models import TimestampedModel
from tenancy.context import get_current_organization_id

from .brain_ontology import (
    CORE_PREDICATES,
    LINK_CONFIDENCES,
    LINK_STATUSES,
    OntologyError,
    normalize_roles,
)


_CONTEXT_DIMENSION_TOKEN = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,119}$")
_ANCHOR_REF_TOKEN = re.compile(r"^[a-z0-9][a-z0-9_.:-]{1,511}$")


def normalize_context_dimensions(value) -> dict[str, list[str]]:
    """Return a bounded, provider-neutral applicability map for one claim."""

    if value in (None, {}):
        return {}
    if not isinstance(value, dict) or len(value) > 32:
        raise ValidationError("context_dimensions must be an object with at most 32 keys")
    normalized: dict[str, list[str]] = {}
    for raw_key in sorted(value):
        key = str(raw_key or "").strip().lower().replace(" ", "_")
        raw_values = value[raw_key]
        if not _CONTEXT_DIMENSION_TOKEN.fullmatch(key):
            raise ValidationError("context_dimensions contains an invalid key")
        if (
            not isinstance(raw_values, list)
            or len(raw_values) > 50
            or any(not isinstance(item, str) for item in raw_values)
        ):
            raise ValidationError(
                "context_dimensions values must be lists of at most 50 strings"
            )
        values = sorted(
            {
                str(item).strip().lower().replace(" ", "_")
                for item in raw_values
                if str(item or "").strip()
            }
        )
        if any(not _CONTEXT_DIMENSION_TOKEN.fullmatch(item) for item in values):
            raise ValidationError("context_dimensions contains an invalid value")
        if values:
            normalized[key] = values
    return normalized


def normalize_anchor_refs(value) -> list[str]:
    """Return bounded canonical entity identities carried by a claim."""

    if value in (None, []):
        return []
    if (
        not isinstance(value, list)
        or len(value) > 50
        or any(not isinstance(item, str) for item in value)
    ):
        raise ValidationError("anchor_refs must be a list of at most 50 strings")
    normalized = sorted({item.strip().lower() for item in value if item.strip()})
    if any(not _ANCHOR_REF_TOKEN.fullmatch(item) or ":" not in item for item in normalized):
        raise ValidationError("anchor_refs contains an invalid entity reference")
    return normalized


class KnowledgeMutationError(ValueError):
    """Raised when immutable knowledge history is changed or hard-deleted."""


class ImmutableKnowledgeQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if kwargs:
            raise KnowledgeMutationError("Organization Knowledge history is immutable")
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        if fields:
            raise KnowledgeMutationError("Organization Knowledge history is immutable")
        return super().bulk_update(objs, fields, batch_size=batch_size)

    def delete(self):
        raise KnowledgeMutationError("Organization Knowledge history is immutable")


class ImmutableKnowledgeRecord(TimestampedModel):
    """Append-only base for records that prove a knowledge effect or claim."""

    objects = models.Manager()
    all_objects = models.Manager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self.pk and not self._state.adding:
            raise KnowledgeMutationError(
                f"{type(self).__name__} records are append-only"
            )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise KnowledgeMutationError(f"{type(self).__name__} records are append-only")


class KnowledgeObject(TimestampedModel):
    """Stable identity for one provider-owned object in one organization."""

    all_objects = models.Manager()

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        TOMBSTONED = "tombstoned", "Tombstoned"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_objects",
    )
    provider_key = models.CharField(max_length=120)
    object_type = models.CharField(max_length=120)
    source_ref = models.CharField(max_length=512)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ACTIVE,
        db_index=True,
    )
    current_revision_id = models.UUIDField(null=True, blank=True, db_index=True)
    retention_until = models.DateTimeField(null=True, blank=True, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    deletion_reason = models.CharField(max_length=255, blank=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-updated_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "provider_key", "object_type", "source_ref"],
                name="org_knowledge_object_identity_uniq",
            ),
            models.CheckConstraint(
                condition=~Q(provider_key=""),
                name="org_knowledge_object_provider_nonempty",
            ),
            models.CheckConstraint(
                condition=~Q(object_type=""),
                name="org_knowledge_object_type_nonempty",
            ),
            models.CheckConstraint(
                condition=~Q(source_ref=""),
                name="org_knowledge_object_source_nonempty",
            ),
            models.CheckConstraint(
                condition=(
                    Q(status="active", deleted_at__isnull=True)
                    | Q(status="tombstoned", deleted_at__isnull=False)
                ),
                name="org_knowledge_object_status_deleted_consistent",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "provider_key", "source_ref"]),
            models.Index(fields=["organization", "object_type", "status"]),
            models.Index(fields=["organization", "retention_until"]),
        ]

    def clean(self):
        errors = {}
        for field_name in ("provider_key", "object_type", "source_ref"):
            if not str(getattr(self, field_name, "")).strip():
                errors[field_name] = "must contain a non-whitespace value"
        if self.status == self.Status.ACTIVE and self.deleted_at is not None:
            errors["deleted_at"] = "active objects cannot have a deletion timestamp"
        if self.status == self.Status.TOMBSTONED and self.deleted_at is None:
            errors["deleted_at"] = "tombstoned objects require a deletion timestamp"
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.provider_key = str(self.provider_key or "").strip()
        self.object_type = str(self.object_type or "").strip()
        self.source_ref = str(self.source_ref or "").strip()
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise KnowledgeMutationError(
            "KnowledgeObject rows are retained; use the tombstone service"
        )


class KnowledgeObjectTypeLabel(TimestampedModel):
    """One organization's own name for a kind of knowledge subject.

    Level 2 of the object-type vocabulary: the tenant names its subjects
    ("Portfolio Company", "Fund", "LP") and each row maps that name to one
    closed core kind plus the label a surface renders. It is configuration as
    data, not a second identity authority: nothing here resolves a subject, and
    no row is needed for a value the library already declares.

    ``label_key`` is the value a provider may publish as ``object_type`` (lower
    snake case); ``display_label`` is what a surface shows. An unmapped
    ``object_type`` is refused by name at a write and reported by name at a
    read; it is never folded into ``unclassified``.
    """

    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_object_type_labels",
    )
    label_key = models.CharField(max_length=120)
    display_label = models.CharField(max_length=200)
    core_kind = models.CharField(max_length=40)
    display_order = models.PositiveSmallIntegerField(default=0)
    #: ``confirmed`` is the only status a read may classify with. ``proposed``
    #: holds a Jev suggestion for a human to confirm; it never resolves.
    status = models.CharField(max_length=20, default="confirmed", db_index=True)
    #: The judgment that produced a proposal: question, chosen value, mass,
    #: latency, cost and model. Empty for a label a human added directly.
    proposal = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["display_order", "label_key", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "label_key"],
                name="ok_object_type_label_uniq",
            ),
            models.CheckConstraint(
                condition=~Q(label_key=""),
                name="ok_object_type_label_key_nonempty",
            ),
            models.CheckConstraint(
                condition=~Q(display_label=""),
                name="ok_object_type_label_display_nonempty",
            ),
            models.CheckConstraint(
                condition=~Q(core_kind=""),
                name="ok_object_type_label_kind_nonempty",
            ),
            models.CheckConstraint(
                condition=Q(status__in=["proposed", "confirmed"]),
                name="ok_object_type_label_status_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "core_kind"],
                name="ok_object_type_label_kind_idx",
            ),
        ]

    def clean(self):
        from .object_types import CORE_KINDS

        errors = {}
        key = str(self.label_key or "").strip().lower()
        if not key or not re.fullmatch(r"[a-z0-9][a-z0-9_]{0,119}", key):
            errors["label_key"] = "must be lower snake case"
        if not str(self.display_label or "").strip():
            errors["display_label"] = "must contain a non-whitespace value"
        if str(self.core_kind or "").strip() not in CORE_KINDS:
            errors["core_kind"] = f"must be one of: {', '.join(CORE_KINDS)}"
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.label_key = str(self.label_key or "").strip().lower()
        self.display_label = str(self.display_label or "").strip()
        self.core_kind = str(self.core_kind or "").strip()
        self.full_clean()
        return super().save(*args, **kwargs)


class KnowledgeRevision(ImmutableKnowledgeRecord):
    """Immutable payload revision for one stable knowledge object."""

    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_revisions",
    )
    knowledge_object = models.ForeignKey(
        KnowledgeObject,
        on_delete=models.CASCADE,
        related_name="revisions",
    )
    revision_number = models.PositiveIntegerField()
    payload = models.JSONField(default=dict)
    content_hash = models.CharField(max_length=64)
    request_hash = models.CharField(max_length=64)
    idempotency_key = models.CharField(max_length=255)
    observed_at = models.DateTimeField()
    supersedes_revision_id = models.UUIDField(null=True, blank=True)

    class Meta:
        ordering = ["knowledge_object_id", "revision_number"]
        constraints = [
            models.UniqueConstraint(
                fields=["knowledge_object", "revision_number"],
                name="org_knowledge_revision_number_uniq",
            ),
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"],
                name="org_knowledge_revision_idempotency_uniq",
            ),
            models.CheckConstraint(
                condition=Q(revision_number__gte=1),
                name="org_knowledge_revision_number_positive",
            ),
            models.CheckConstraint(
                condition=~Q(idempotency_key=""),
                name="org_knowledge_revision_idempotency_nonempty",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "knowledge_object", "-revision_number"]),
            models.Index(fields=["organization", "observed_at"]),
        ]

    def clean(self):
        if self.knowledge_object_id and self.organization_id:
            if self.knowledge_object.organization_id != self.organization_id:
                raise ValidationError(
                    {"knowledge_object": "object and revision organizations must match"}
                )
        if not str(self.idempotency_key or "").strip():
            raise ValidationError({"idempotency_key": "must contain a non-whitespace value"})

    def save(self, *args, **kwargs):
        self.idempotency_key = str(self.idempotency_key or "").strip()
        self.full_clean()
        return super().save(*args, **kwargs)


class KnowledgeEvidence(ImmutableKnowledgeRecord):
    """Citable source observation attached to an immutable revision."""

    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_evidence",
    )
    revision = models.ForeignKey(
        KnowledgeRevision,
        on_delete=models.CASCADE,
        related_name="evidence",
    )
    source_type = models.CharField(max_length=120)
    source_ref = models.CharField(max_length=512)
    observed_at = models.DateTimeField()
    locator = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["observed_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "revision", "source_type", "source_ref"],
                name="org_knowledge_evidence_identity_uniq",
            ),
            models.CheckConstraint(
                condition=~Q(source_type=""),
                name="org_knowledge_evidence_type_nonempty",
            ),
            models.CheckConstraint(
                condition=~Q(source_ref=""),
                name="org_knowledge_evidence_source_nonempty",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "revision", "observed_at"]),
            models.Index(fields=["organization", "source_type", "source_ref"]),
        ]

    def clean(self):
        if self.revision_id and self.organization_id:
            if self.revision.organization_id != self.organization_id:
                raise ValidationError({"revision": "revision and evidence organizations must match"})
        for field_name in ("source_type", "source_ref"):
            if not str(getattr(self, field_name, "")).strip():
                raise ValidationError({field_name: "must contain a non-whitespace value"})

    def save(self, *args, **kwargs):
        self.source_type = str(self.source_type or "").strip()
        self.source_ref = str(self.source_ref or "").strip()
        self.full_clean()
        return super().save(*args, **kwargs)


class KnowledgeTombstone(ImmutableKnowledgeRecord):
    """Append-only deletion marker for a provider/source identity."""

    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_tombstones",
    )
    provider_key = models.CharField(max_length=120)
    source_ref = models.CharField(max_length=512)
    reason = models.CharField(max_length=255)
    idempotency_key = models.CharField(max_length=255)
    request_hash = models.CharField(max_length=64)

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "provider_key", "source_ref"],
                name="org_knowledge_tombstone_identity_uniq",
            ),
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"],
                name="org_knowledge_tombstone_idempotency_uniq",
            ),
            models.CheckConstraint(
                condition=~Q(provider_key=""),
                name="org_knowledge_tombstone_provider_nonempty",
            ),
            models.CheckConstraint(
                condition=~Q(source_ref=""),
                name="org_knowledge_tombstone_source_nonempty",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "provider_key", "source_ref"]),
        ]

    def clean(self):
        for field_name in ("provider_key", "source_ref", "reason", "idempotency_key"):
            if not str(getattr(self, field_name, "")).strip():
                raise ValidationError({field_name: "must contain a non-whitespace value"})

    def save(self, *args, **kwargs):
        for field_name in ("provider_key", "source_ref", "reason", "idempotency_key"):
            setattr(self, field_name, str(getattr(self, field_name, "") or "").strip())
        self.full_clean()
        return super().save(*args, **kwargs)


class KnowledgeInvalidation(ImmutableKnowledgeRecord):
    """Immutable link proving that a tombstone invalidated a revision."""

    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_invalidations",
    )
    tombstone = models.ForeignKey(
        KnowledgeTombstone,
        on_delete=models.CASCADE,
        related_name="invalidations",
    )
    revision = models.ForeignKey(
        KnowledgeRevision,
        on_delete=models.CASCADE,
        related_name="invalidations",
    )

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "tombstone", "revision"],
                name="org_knowledge_invalidation_uniq",
            ),
        ]

    def clean(self):
        errors = {}
        if self.tombstone_id and self.tombstone.organization_id != self.organization_id:
            errors["tombstone"] = "tombstone and invalidation organizations must match"
        if self.revision_id and self.revision.organization_id != self.organization_id:
            errors["revision"] = "revision and invalidation organizations must match"
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class KnowledgeRelationship(ImmutableKnowledgeRecord):
    """Typed, organization-local relationship reserved for bounded expansion."""

    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_relationships",
    )
    source_object = models.ForeignKey(
        KnowledgeObject,
        on_delete=models.CASCADE,
        related_name="outgoing_knowledge_relationships",
    )
    target_object = models.ForeignKey(
        KnowledgeObject,
        on_delete=models.CASCADE,
        related_name="incoming_knowledge_relationships",
    )
    relationship_type = models.CharField(max_length=120)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "source_object", "target_object", "relationship_type"],
                name="org_knowledge_relationship_uniq",
            ),
            models.CheckConstraint(
                condition=~Q(relationship_type=""),
                name="org_knowledge_relationship_type_nonempty",
            ),
            models.CheckConstraint(
                condition=~Q(source_object=models.F("target_object")),
                name="org_knowledge_relationship_not_self",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "source_object", "relationship_type"]),
            models.Index(fields=["organization", "target_object", "relationship_type"]),
        ]

    def clean(self):
        errors = {}
        if self.source_object_id and self.source_object.organization_id != self.organization_id:
            errors["source_object"] = "source and relationship organizations must match"
        if self.target_object_id and self.target_object.organization_id != self.organization_id:
            errors["target_object"] = "target and relationship organizations must match"
        if not str(self.relationship_type or "").strip():
            errors["relationship_type"] = "must contain a non-whitespace value"
        if self.source_object_id and self.source_object_id == self.target_object_id:
            errors["target_object"] = "self relationships are not allowed"
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.relationship_type = str(self.relationship_type or "").strip()
        self.full_clean()
        return super().save(*args, **kwargs)


def served_claim_ids_for(operation, result_payload) -> list[str]:
    """The claim ids one receipt served, as the usage read counts them.

    ``resolve`` returns its claims under ``payload["claims"]``; every other
    claim-bearing operation (today ``operational_context``) returns them under
    ``payload["selection"]["included"]``. Ids are stripped, de-duplicated in
    first-seen order, and capped at 64 characters because no revision id can be
    longer -- an unbounded value would grow an append-only audit row without
    limit. Non-object items and non-string ids are ignored rather than trusted.
    Migration 0032 carries a frozen SQL copy of this rule for the backfill and
    ``tests/test_access_grants.py`` pins the two against each other.
    """

    if not isinstance(result_payload, Mapping):
        return []
    if operation == "resolve":
        included = result_payload.get("claims") or ()
    else:
        selection = result_payload.get("selection")
        included = selection.get("included") or () if isinstance(selection, Mapping) else ()
    claim_ids: list[str] = []
    for item in included:
        if not isinstance(item, Mapping):
            continue
        claim_id = str(item.get("claim_id") or "").strip()
        if not claim_id or len(claim_id) > 64 or claim_id in claim_ids:
            continue
        claim_ids.append(claim_id)
    return claim_ids


class KnowledgeAccessReceipt(ImmutableKnowledgeRecord):
    """Append-only receipt for every knowledge read or mutation."""

    all_objects = models.Manager()

    class Status(models.TextChoices):
        SUCCEEDED = "succeeded", "Succeeded"
        DENIED = "denied", "Denied"
        TRUNCATED = "truncated", "Truncated"
        FAILED = "failed", "Failed"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_access_receipts",
    )
    request_id = models.CharField(max_length=255)
    actor_id = models.CharField(max_length=255)
    permission_scope = models.JSONField(default=list)
    purpose = models.CharField(max_length=255)
    operation = models.CharField(max_length=80)
    status = models.CharField(max_length=20, choices=Status.choices)
    object_count = models.PositiveIntegerField(default=0)
    latency_ms = models.PositiveIntegerField(default=0)
    token_count = models.PositiveIntegerField(null=True, blank=True)
    cost_usd = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    target_revision_id = models.UUIDField(null=True, blank=True)
    target_tombstone_id = models.UUIDField(null=True, blank=True)
    request_hash = models.CharField(max_length=64, blank=True)
    result_hash = models.CharField(max_length=64, blank=True)
    result_payload = models.JSONField(default=dict, blank=True)
    # Claim ids this receipt served, derived from the payload beside it at
    # insert time. The workspace usage read has to ask "which receipts served
    # this claim", and the only place that answer existed was inside
    # ``result_payload`` as JSON with no indexable shape, so the read parsed
    # every receipt of the organization (131,731 of them when this was
    # measured) and grew with every knowledge read the product records.
    # NULL means "not derived yet" -- legacy rows until migration 0032
    # backfills them -- so the read can tell that state apart from a receipt
    # that legitimately served no claim (``[]``). Nothing updates it after
    # insert: the row is append-only, and this is the one column migration
    # 0031's replacement guard allows a backfill to set.
    served_claim_ids = ArrayField(
        models.TextField(), null=True, blank=True, default=None
    )
    requested_budgets = models.JSONField(default=dict, blank=True)
    enforced_budgets = models.JSONField(default=dict, blank=True)
    consumption = models.JSONField(default=dict, blank=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "request_id"],
                name="org_knowledge_receipt_request_uniq",
            ),
            models.CheckConstraint(
                condition=~Q(request_id=""),
                name="org_knowledge_receipt_request_nonempty",
            ),
            models.CheckConstraint(
                condition=~Q(actor_id=""),
                name="org_knowledge_receipt_actor_nonempty",
            ),
            models.CheckConstraint(
                condition=~Q(purpose=""),
                name="org_knowledge_receipt_purpose_nonempty",
            ),
            models.CheckConstraint(
                condition=~Q(operation=""),
                name="org_knowledge_receipt_operation_nonempty",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "operation", "created_at"]),
            models.Index(fields=["organization", "status", "created_at"]),
            # The workspace usage read probes "which receipts served this claim"
            # with an array overlap; without this it walks and parses every
            # receipt of the organization (131,731 on staging when measured).
            GinIndex(
                fields=["served_claim_ids"],
                name="ok_receipt_served_claims_gin",
            ),
            # Only rows whose derived ids were never written. Empty after the
            # backfill, so this costs no entries on the write path, and it keeps
            # the reader's legacy branch an index scan instead of a table scan.
            models.Index(
                fields=["organization", "created_at"],
                name="ok_receipt_pending_idx",
                condition=Q(served_claim_ids__isnull=True),
            ),
        ]

    def clean(self):
        errors = {}
        for field_name in ("request_id", "actor_id", "purpose", "operation"):
            if not str(getattr(self, field_name, "")).strip():
                errors[field_name] = "must contain a non-whitespace value"
        if not self.permission_scope:
            errors["permission_scope"] = "must contain at least one permission"
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        for field_name in ("request_id", "actor_id", "purpose", "operation"):
            setattr(self, field_name, str(getattr(self, field_name, "") or "").strip())
        self.permission_scope = sorted({str(value).strip() for value in self.permission_scope if str(value).strip()})
        # One extraction rule, applied on the one path every product writer takes
        # (``_record_result``, ``services._create_receipt``, ``judgment_shadow``;
        # no product ``bulk_create`` exists, and the census case in
        # ``tests/test_access_grants.py`` fails when a new write path appears).
        self.served_claim_ids = served_claim_ids_for(
            self.operation, self.result_payload
        )
        # ROW-ORGANIZATION VERSUS AMBIENT-SCOPE REFUSAL (coordinator security
        # review, finding 3, adjudicated REAL and fixed here; the row-300
        # precedent binds at the append-only CALLER for exactly this reason).
        # ``organization_id`` below is a MODEL FIELD, not the validated
        # request context: a writer that copies ANOTHER organization onto the
        # row while a live ambient scope names this one would bind and place
        # that org's tenant database from an unvalidated field. Every product
        # writer today sets the field from a context the entry validated
        # against the ambient scope (``lifecycle._record_result``,
        # ``services._create_receipt``) or binds its own unit for the same org
        # (``judgment_shadow.record_shadow_decision``), so a disagreement is
        # not constructible on a current path -- this refusal is what makes
        # that stay true. A caller with NO ambient organization keeps today's
        # behaviour: the wrap below binds the row's own organization.
        ambient = get_current_organization_id()
        if ambient is not None and str(ambient) != str(self.organization_id or ""):
            from .services import KnowledgeScopeError

            raise KnowledgeScopeError(
                "a knowledge receipt may not be written for another "
                "organization while a live ambient organization scope is set"
            )
        # BOUND TENANT (routed-access-binds slice 8): ``full_clean`` runs the
        # unique validation as a routed org-scoped read and the insert below
        # routes a routed write, and every receipt writer in this module
        # routes through ``save`` -- the three ``.create`` sites
        # (``lifecycle._record_result``, ``services._create_receipt``,
        # ``judgment_shadow.record_shadow_decision``), so the wrap closes the
        # ``models.KnowledgeAccessReceipt.save`` marker family on every
        # writer that exists. BULK PATHS ARE OUTSIDE IT:
        # ``bulk_create`` and ``queryset.update()`` bypass ``save`` and would
        # run unbound; none exists in the product code (censused 2026-11-08),
        # and a future one must open its own
        # ``services._bound_tenant_read`` -- the same statement this comment
        # makes about the refusal below. The import is function-level because
        # ``services`` imports this module. See ``services._bound_tenant_read``
        # for the measured finding and the idiom.
        from .services import _bound_tenant_read

        with _bound_tenant_read(self.organization_id):
            # The four CheckConstraints are the non-blank rule ``clean`` already enforces, and
            # the database enforces them too; validating each as its own savepointed query put
            # twelve statements on every receipt a read writes.
            self.full_clean(validate_constraints=False)
            return super().save(*args, **kwargs)


class KnowledgeCandidate(ImmutableKnowledgeRecord):
    """Non-activating, schema-validated candidate derived from intake evidence."""

    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_candidates",
    )
    source_revision = models.ForeignKey(
        KnowledgeRevision,
        on_delete=models.CASCADE,
        related_name="knowledge_candidates",
    )
    claim_type = models.CharField(max_length=120)
    subject_ref = models.CharField(max_length=512)
    anchor_refs = models.JSONField(default=list, blank=True)
    context_dimensions = models.JSONField(default=dict, blank=True)
    epistemic_class = models.CharField(max_length=40)
    payload = models.JSONField(default=dict)
    payload_hash = models.CharField(max_length=64)
    evidence_hash = models.CharField(max_length=64)
    candidate_hash = models.CharField(max_length=64)
    derivation_hash = models.CharField(max_length=64)
    compiler_key = models.CharField(max_length=120)
    compiler_version = models.CharField(max_length=40)
    compiler_kind = models.CharField(max_length=40)
    compiler_receipt_ref = models.CharField(max_length=512, blank=True)
    derivation = models.JSONField(default=dict)
    derivation_manifest = models.JSONField(default=dict)
    derivation_manifest_hash = models.CharField(max_length=64, blank=True)
    request_hash = models.CharField(max_length=64)
    idempotency_key = models.CharField(max_length=255)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "candidate_hash"],
                name="org_knowledge_candidate_hash_uniq",
            ),
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"],
                name="org_knowledge_candidate_idempotency_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "claim_type", "subject_ref"]),
            models.Index(fields=["organization", "source_revision"]),
            GinIndex(fields=["anchor_refs"], name="ok_candidate_anchors_gin"),
            # ``_pending_candidate_queryset`` / ``open_loops_page`` reads
            # pending candidates ordered by ``(created_at, id)`` without
            # scanning wide JSONB ``payload`` / ``derivation`` heap rows.
            models.Index(
                fields=["organization", "created_at", "id"],
                include=["compiler_key", "source_revision"],
                name="ok_cand_org_created_idx",
            ),
        ]

    def clean(self):
        if (
            self.source_revision_id
            and self.organization_id
            and self.source_revision.organization_id != self.organization_id
        ):
            raise ValidationError(
                {"source_revision": "candidate and source organizations must match"}
            )
        for field_name in (
            "claim_type",
            "subject_ref",
            "compiler_key",
            "compiler_version",
            "compiler_kind",
            "idempotency_key",
        ):
            if not str(getattr(self, field_name, "") or "").strip():
                raise ValidationError({field_name: "must contain a non-whitespace value"})

    def save(self, *args, **kwargs):
        self.anchor_refs = normalize_anchor_refs(self.anchor_refs)
        self.context_dimensions = normalize_context_dimensions(self.context_dimensions)
        self.full_clean()
        return super().save(*args, **kwargs)


class AcceptedKnowledgeProjection(TimestampedModel):
    """Stable, active identity whose pointer is changed only by publication."""

    all_objects = models.Manager()

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        RETRACTED = "retracted", "Retracted"
        INVALIDATED = "invalidated", "Invalidated"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="accepted_knowledge_projections",
    )
    publisher_key = models.CharField(max_length=120)
    object_type = models.CharField(max_length=120)
    subject_ref = models.CharField(max_length=512)
    context_dimensions = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ACTIVE,
        db_index=True,
    )
    current_revision_id = models.UUIDField(null=True, blank=True, db_index=True)
    search_document = models.TextField(default="", blank=True)
    access_policy_ref = models.CharField(max_length=255, blank=True, db_index=True)
    required_access_grants = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["publisher_key", "object_type", "subject_ref", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "publisher_key", "object_type", "subject_ref"],
                name="org_accepted_projection_identity_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "object_type", "status"],
                name="ok_accepted_state_idx",
            ),
            GinIndex(
                fields=["search_document"],
                name="ok_accepted_search_gin",
                opclasses=["gin_trgm_ops"],
            ),
            GinIndex(
                fields=["context_dimensions"],
                name="ok_accepted_dims_gin",
            ),
            # The column list the authorization predicate, the population count
            # and the revision-set hash all read, without touching the wide
            # ``search_document`` heap rows: measured as the repeated statement
            # (2.1-4.2 s at 5,674 claims) before this index.
            models.Index(
                fields=["organization"],
                include=[
                    "id",
                    "current_revision_id",
                    "object_type",
                    "subject_ref",
                    "publisher_key",
                    "required_access_grants",
                ],
                name="ok_projection_active_scope_idx",
                condition=Q(status="active"),
            ),
            # ``_inactive_evolution`` reads exactly this slice, newest first;
            # without the index it scans and sorts the whole table (2.1 s).
            models.Index(
                fields=["organization", "-updated_at"],
                name="ok_projection_inactive_idx",
                condition=Q(
                    required_access_grants=[],
                    status__in=["retracted", "invalidated"],
                ),
            ),
            # ``_restricted_entity_subject_keys``, ``_has_hidden_projections``,
            # and ``_pending_candidate_queryset`` probe projections with
            # non-empty access grants; without this partial index each scans
            # every projection (~100k rows on staging) to return zero rows for
            # unrestricted tenants.
            models.Index(
                fields=["organization", "object_type", "subject_ref"],
                include=[
                    "id",
                    "status",
                    "current_revision_id",
                    "required_access_grants",
                ],
                name="ok_proj_restricted_scope_idx",
                condition=~Q(required_access_grants=[]),
            ),
            # ``_pending_candidate_queryset`` grant-checks candidates against
            # ``(organization, object_type, subject_ref)`` without knowing
            # ``publisher_key``; covering ``required_access_grants`` avoids
            # scanning the full projection table per request.
            models.Index(
                fields=["organization", "object_type", "subject_ref"],
                include=["required_access_grants"],
                name="ok_proj_org_subject_grants_idx",
            ),
        ]

    def delete(self, *args, **kwargs):
        raise KnowledgeMutationError(
            "Accepted projections are retracted or invalidated, not hard-deleted"
        )

    def save(self, *args, **kwargs):
        self.context_dimensions = normalize_context_dimensions(self.context_dimensions)
        return super().save(*args, **kwargs)


# Sorted mirror of ``effect_ledger.NON_KNOWLEDGE_CLAIM_TYPES`` for partial
# index predicates without introducing a models <-> effect_ledger import cycle.
# Guarded by ``test_open_loops_query_plans.py``.
_NON_KNOWLEDGE_CLAIM_TYPES_FOR_INDEX: tuple[str, ...] = (
    "action_informed_by_claim",
    "governed_action_outcome",
    "integration_terminal_outcome",
    "research_stage_outcome",
)


class AcceptedKnowledgeRevision(ImmutableKnowledgeRecord):
    """Immutable accepted claim with its complete admission and derivation proof."""

    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="accepted_knowledge_revisions",
    )
    projection = models.ForeignKey(
        AcceptedKnowledgeProjection,
        on_delete=models.CASCADE,
        related_name="revisions",
    )
    candidate = models.ForeignKey(
        KnowledgeCandidate,
        on_delete=models.CASCADE,
        related_name="accepted_revisions",
    )
    revision_number = models.PositiveIntegerField()
    claim_type = models.CharField(max_length=120)
    anchor_refs = models.JSONField(default=list, blank=True)
    context_dimensions = models.JSONField(default=dict, blank=True)
    epistemic_class = models.CharField(max_length=40)
    payload = models.JSONField(default=dict)
    payload_hash = models.CharField(max_length=64)
    evidence_hash = models.CharField(max_length=64)
    candidate_hash = models.CharField(max_length=64)
    derivation_hash = models.CharField(max_length=64)
    publisher_key = models.CharField(max_length=120)
    publisher_version = models.CharField(max_length=40)
    authority_key = models.CharField(max_length=120)
    authority_type = models.CharField(max_length=40)
    authority_version = models.CharField(max_length=40)
    approval_receipt_ref = models.CharField(max_length=512, blank=True)
    admission_receipt = models.JSONField(default=dict)
    derivation = models.JSONField(default=dict)
    derivation_manifest = models.JSONField(default=dict)
    derivation_manifest_hash = models.CharField(max_length=64, blank=True)
    access_policy = models.ForeignKey(
        "KnowledgeAccessPolicy",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="accepted_revisions",
    )
    access_policy_hash = models.CharField(max_length=64, blank=True)
    effective_at = models.DateTimeField()
    as_of = models.DateTimeField()
    valid_until = models.DateTimeField(null=True, blank=True)
    contradiction_refs = models.JSONField(default=list, blank=True)
    supersedes_revision_id = models.UUIDField(null=True, blank=True)
    request_hash = models.CharField(max_length=64)
    idempotency_key = models.CharField(max_length=255)

    class Meta:
        ordering = ["projection", "revision_number"]
        constraints = [
            models.UniqueConstraint(
                fields=["projection", "revision_number"],
                name="org_accepted_revision_number_uniq",
            ),
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"],
                name="org_accepted_revision_idempotency_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "claim_type", "as_of"]),
            models.Index(fields=["organization", "projection", "-revision_number"]),
            # The library-version trigger recomputes the earliest future
            # ``valid_until`` for one organization on every write, so it needs a
            # bounded index probe rather than a table scan.
            models.Index(
                fields=["organization", "valid_until"],
                name="ok_revision_valid_until_idx",
            ),
            GinIndex(
                fields=["context_dimensions"],
                name="ok_revision_dims_gin",
            ),
            GinIndex(fields=["anchor_refs"], name="ok_revision_anchors_gin"),
            # ``_eligible_projections``, ``_clean_up_items``, and
            # ``_fresh_look_items`` read knowledge claims excluding non-knowledge
            # outcome/effect records (which can be >98% of all revisions).
            models.Index(
                fields=["organization", "projection", "id"],
                include=["claim_type", "as_of"],
                name="ok_rev_knowledge_claim_idx",
                condition=~Q(claim_type__in=_NON_KNOWLEDGE_CLAIM_TYPES_FOR_INDEX),
            ),
            # ``_pending_candidate_queryset`` anti-joins candidates against
            # accepted revisions by ``(organization, candidate)`` without
            # scanning the revision heap.
            models.Index(
                fields=["organization", "candidate"],
                name="ok_rev_org_candidate_idx",
            ),
        ]

    def clean(self):
        errors = {}
        if (
            self.projection_id
            and self.organization_id
            and self.projection.organization_id != self.organization_id
        ):
            errors["projection"] = "projection and revision organizations must match"
        if (
            self.candidate_id
            and self.organization_id
            and self.candidate.organization_id != self.organization_id
        ):
            errors["candidate"] = "candidate and revision organizations must match"
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.anchor_refs = normalize_anchor_refs(self.anchor_refs)
        self.context_dimensions = normalize_context_dimensions(self.context_dimensions)
        self.full_clean()
        if not self._state.adding:
            return super().save(*args, **kwargs)
        # The catalog identity key is stored once, with the revision, never updated: the
        # revision table is append-only by trigger, so the key lives in its own
        # insert-only table and both rows commit or neither does.
        from .identity_key import record_identity_key

        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            saved = super().save(*args, **kwargs)
            record_identity_key(self, using=using)
        return saved


class AcceptedKnowledgeIdentityKey(models.Model):
    """The catalog identity key of one accepted revision, stored for ordered reads.

    Insert-only (strict RLS plus the immutable-history trigger, migration 0022) and keyed
    by the revision it describes. See ``identity_key.py`` for what the key is and why it
    cannot be an index on the revision table.
    """

    objects = models.Manager()
    revision = models.OneToOneField(
        AcceptedKnowledgeRevision,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="identity_key_row",
    )
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="accepted_knowledge_identity_keys",
    )
    identity_key = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["organization", "identity_key", "revision"],
                name="ok_identity_key_scan_idx",
                condition=Q(
                    LessThanOrEqual(
                        models.Func(
                            "identity_key",
                            function="octet_length",
                            output_field=models.IntegerField(),
                        ),
                        models.Value(2000),
                    )
                ),
            ),
            models.Index(
                fields=["organization", "revision"],
                name="ok_identity_key_overflow_idx",
                condition=Q(
                    GreaterThan(
                        models.Func(
                            "identity_key",
                            function="octet_length",
                            output_field=models.IntegerField(),
                        ),
                        models.Value(2000),
                    )
                ),
            ),
        ]


class KnowledgeCandidateInput(ImmutableKnowledgeRecord):
    """Original accepted inputs for a multi-source candidate; never a report proxy."""

    all_objects = models.Manager()
    organization = models.ForeignKey("users.Organization", on_delete=models.CASCADE)
    candidate = models.ForeignKey(KnowledgeCandidate, on_delete=models.PROTECT, related_name="inputs")
    accepted_revision = models.ForeignKey(AcceptedKnowledgeRevision, on_delete=models.PROTECT)
    role = models.CharField(max_length=12, choices=(("supporting", "Supporting"), ("opposing", "Opposing")))
    position = models.PositiveSmallIntegerField()
    integrity_hash = models.CharField(max_length=64)

    class Meta:
        ordering = ["position", "id"]
        constraints = [
            models.UniqueConstraint(fields=["candidate", "accepted_revision"], name="ok_candidate_input_revision_uniq"),
            models.UniqueConstraint(fields=["candidate", "position"], name="ok_candidate_input_position_uniq"),
        ]

    def clean(self):
        if self.candidate.organization_id != self.organization_id or self.accepted_revision.organization_id != self.organization_id:
            raise ValidationError("candidate inputs must belong to the same organization")
        if self.integrity_hash != self.accepted_revision.candidate_hash:
            raise ValidationError("candidate input integrity hash does not match")
        if self.accepted_revision.candidate.compiler_key == "organization_knowledge_reflection":
            raise ValidationError("reflection cannot corroborate another reflection")

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class AcceptedKnowledgeRetraction(ImmutableKnowledgeRecord):
    """Append-only proof that an accepted projection was explicitly retracted."""

    all_objects = models.Manager()
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="accepted_knowledge_retractions",
    )
    projection = models.ForeignKey(
        AcceptedKnowledgeProjection,
        on_delete=models.CASCADE,
        related_name="retractions",
    )
    revision = models.ForeignKey(
        AcceptedKnowledgeRevision,
        on_delete=models.CASCADE,
        related_name="retractions",
    )
    reason = models.CharField(max_length=255)
    authority_key = models.CharField(max_length=120)
    authority_receipt_ref = models.CharField(max_length=512)
    request_hash = models.CharField(max_length=64)
    idempotency_key = models.CharField(max_length=255)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"],
                name="org_accepted_retraction_idempotency_uniq",
            )
        ]


class AcceptedKnowledgeInvalidation(ImmutableKnowledgeRecord):
    """Append-only proof that source deletion invalidated an accepted claim."""

    all_objects = models.Manager()
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="accepted_knowledge_invalidations",
    )
    tombstone = models.ForeignKey(
        KnowledgeTombstone,
        on_delete=models.CASCADE,
        related_name="accepted_invalidations",
    )
    revision = models.ForeignKey(
        AcceptedKnowledgeRevision,
        on_delete=models.CASCADE,
        related_name="invalidations",
    )
    reason = models.CharField(max_length=255)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "tombstone", "revision"],
                name="org_accepted_invalidation_uniq",
            )
        ]


class AcceptedKnowledgeRelationship(ImmutableKnowledgeRecord):
    """Accepted-only graph edge used by bounded deterministic expansion."""

    all_objects = models.Manager()
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="accepted_knowledge_relationships",
    )
    source_projection = models.ForeignKey(
        AcceptedKnowledgeProjection,
        on_delete=models.CASCADE,
        related_name="outgoing_relationships",
    )
    target_projection = models.ForeignKey(
        AcceptedKnowledgeProjection,
        on_delete=models.CASCADE,
        related_name="incoming_relationships",
    )
    relationship_type = models.CharField(max_length=120)
    evidence_revision = models.ForeignKey(
        AcceptedKnowledgeRevision,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="evidenced_relationships",
    )

    class Meta:
        ordering = ["relationship_type", "source_projection_id", "target_projection_id"]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "organization",
                    "source_projection",
                    "target_projection",
                    "relationship_type",
                ],
                name="org_accepted_relationship_uniq",
            ),
            models.CheckConstraint(
                condition=~Q(source_projection=models.F("target_projection")),
                name="org_accepted_relationship_not_self",
            ),
        ]


class KnowledgeTriageAnnotation(ImmutableKnowledgeRecord):
    """Append-only judgment annotation over one review subject.

    Labels and orders the human review queue; it never admits, rejects, merges,
    or removes anything. The latest annotation per subject wins at read time.
    """

    all_objects = models.Manager()

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(subject_kind__in=["candidate", "identity_review"]),
                name="org_knowledge_triage_subject_kind_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(subject_kind="candidate", candidate__isnull=False)
                    | (Q(subject_kind="identity_review") & ~Q(subject_key=""))
                ),
                name="org_knowledge_triage_subject_reference_consistent",
            ),
            models.CheckConstraint(
                condition=Q(priority_rank__gte=0),
                name="org_knowledge_triage_priority_nonnegative",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "subject_kind", "subject_key"]),
            models.Index(fields=["organization", "candidate", "-created_at"]),
        ]

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_triage_annotations",
    )
    candidate = models.ForeignKey(
        KnowledgeCandidate,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="triage_annotations",
    )
    subject_kind = models.CharField(max_length=40)
    subject_key = models.CharField(max_length=255, blank=True)
    label = models.CharField(max_length=60)
    priority_rank = models.PositiveIntegerField(default=1)
    detail = models.JSONField(default=dict)
    judgment_receipt = models.JSONField(default=dict)

    def clean(self):
        if self.subject_kind == "candidate" and self.candidate_id is None:
            raise ValidationError({"candidate": "candidate annotations require the candidate"})
        if self.subject_kind == "candidate" and not self.subject_key:
            self.subject_key = str(self.candidate_id)
        if self.subject_kind == "identity_review" and not self.subject_key.strip():
            raise ValidationError({"subject_key": "identity annotations require a subject key"})
        if self.candidate_id is not None and self.organization_id:
            if self.candidate.organization_id != self.organization_id:
                raise ValidationError(
                    {"candidate": "annotation and candidate organizations must match"}
                )
        if not str(self.label or "").strip():
            raise ValidationError({"label": "must contain a non-whitespace value"})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class KnowledgeMaintenanceProposal(ImmutableKnowledgeRecord):
    """Append-only Nightly review proposal over one accepted claim (or pair).

    A proposal is a suggestion, never an execution: nothing here retracts, merges
    or refreshes accepted knowledge. Execution stays with the existing
    retraction and supersession paths behind a human or registered-authority
    receipt, recorded as a :class:`KnowledgeMaintenanceDecision`. "Open" means
    a proposal row with no decision row. Target ids are soft UUID references
    (no FK) so a proposal keeps pointing at the claim it described even after
    that claim is later retracted or superseded.
    """

    all_objects = models.Manager()

    class Kind(models.TextChoices):
        RETIRE = "retire", "Retire"
        MERGE = "merge", "Merge"
        REFRESH = "refresh", "Refresh"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_maintenance_proposals",
    )
    kind = models.CharField(max_length=20, choices=Kind.choices)
    target_projection_id = models.UUIDField()
    target_revision_id = models.UUIDField()
    merge_into_revision_id = models.UUIDField(null=True, blank=True)
    target_key = models.CharField(max_length=255)
    rationale = models.TextField()
    judgment_receipt = models.JSONField(default=dict, blank=True)
    run_day = models.DateField()

    class Meta:
        ordering = ["run_day", "kind", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "run_day", "kind", "target_key"],
                name="ok_maintenance_proposal_run_uniq",
            ),
            models.CheckConstraint(
                condition=Q(kind__in=["retire", "merge", "refresh"]),
                name="ok_maintenance_proposal_kind_valid",
            ),
            models.CheckConstraint(
                condition=~Q(rationale=""),
                name="ok_maintenance_proposal_rationale_nonempty",
            ),
            models.CheckConstraint(
                condition=Q(merge_into_revision_id__isnull=False, kind="merge")
                | Q(kind__in=["retire", "refresh"]),
                name="ok_maintenance_proposal_merge_target_consistent",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "run_day", "kind"],
                name="okl_proposal_run_idx",
            ),
            models.Index(
                fields=["organization", "target_projection_id"],
                name="okl_proposal_target_idx",
            ),
        ]

    def clean(self):
        if not str(self.rationale or "").strip():
            raise ValidationError({"rationale": "must contain a non-whitespace value"})

    def save(self, *args, **kwargs):
        self.target_key = self._canonical_target_key()
        self.full_clean()
        return super().save(*args, **kwargs)

    def _canonical_target_key(self) -> str:
        base = f"{self.target_projection_id}:{self.target_revision_id}"
        if self.merge_into_revision_id is not None:
            return f"{base}>{self.merge_into_revision_id}"
        return base


class KnowledgeMaintenanceDecision(ImmutableKnowledgeRecord):
    """Append-only human or registered-authority answer to one proposal.

    One decision per proposal (enforced by the one-to-one link). A proposal is
    "open" until this row exists; ``actioned`` points at the receipt that proved
    execution through the existing retraction or supersession path, and
    ``dismissed`` records why the reviewer declined. Nothing is deleted.
    """

    all_objects = models.Manager()

    class Outcome(models.TextChoices):
        ACTIONED = "actioned", "Actioned"
        DISMISSED = "dismissed", "Dismissed"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_maintenance_decisions",
    )
    proposal = models.OneToOneField(
        KnowledgeMaintenanceProposal,
        on_delete=models.PROTECT,
        related_name="decision",
    )
    outcome = models.CharField(max_length=20, choices=Outcome.choices)
    actor_id = models.CharField(max_length=255)
    receipt_ref = models.CharField(max_length=512)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(outcome__in=["actioned", "dismissed"]),
                name="ok_maintenance_decision_outcome_valid",
            ),
            models.CheckConstraint(
                condition=~Q(actor_id=""),
                name="ok_maintenance_decision_actor_nonempty",
            ),
            models.CheckConstraint(
                condition=~Q(receipt_ref=""),
                name="ok_maintenance_decision_receipt_nonempty",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "created_at"],
                name="okl_decision_run_idx",
            ),
        ]

    def clean(self):
        errors = {}
        if self.proposal_id and self.organization_id:
            if self.proposal.organization_id != self.organization_id:
                errors["proposal"] = "decision and proposal organizations must match"
        for field_name in ("actor_id", "receipt_ref"):
            if not str(getattr(self, field_name, "") or "").strip():
                errors[field_name] = "must contain a non-whitespace value"
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.actor_id = str(self.actor_id or "").strip()
        self.receipt_ref = str(self.receipt_ref or "").strip()
        self.full_clean()
        return super().save(*args, **kwargs)


class KnowledgeClaimUsageRollup(TimestampedModel):
    """Derived, rebuildable per-day read rollup for one accepted claim.

    Graph-snapshot pattern: each nightly run REPLACES its own ``rollup_day``
    partition (same-day re-runs add nothing) and never deletes older
    partitions, so read history accumulates day by day and the "not read in 90
    days" rule can be answered from the rollup alone. Every row is
    reconstructible from the ``KnowledgeAccessReceipt`` rows of its window, so
    the table deliberately carries NO immutable-history trigger; audit
    questions route to the append-only receipt tables, never here.

    ``claim_id`` is the accepted revision id a receipt named (the shape
    ``resolve``/``browse``/``operational_context``/``evidence`` receipts already
    carry); ``projection_id`` is stored when the receipt carried it and is
    otherwise resolved from the immutable revision, so reads of superseded
    revisions still count as reads of the same subject.
    """

    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_claim_usage_rollups",
    )
    rollup_day = models.DateField(db_index=True)
    claim_id = models.UUIDField()
    projection_id = models.UUIDField(null=True, blank=True)
    read_count = models.PositiveIntegerField(default=0)
    operations = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["rollup_day", "claim_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "rollup_day", "claim_id"],
                name="ok_claim_usage_rollup_uniq",
            ),
            models.CheckConstraint(
                condition=Q(read_count__gte=1),
                name="ok_claim_usage_rollup_read_positive",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "projection_id", "rollup_day"],
                name="okl_rollup_proj_idx",
            ),
        ]


class KnowledgeGraphSnapshot(TimestampedModel):
    """Derived, rebuildable read model of one organization's accepted graph.

    Snapshot rows are REPLACED per run rather than appended: a build writes a
    ``building`` row, flips it to ``ready`` in one transaction that retires the
    prior ready snapshot, and leaves at most one ready snapshot per
    organization. These tables hold NO unique audit truth -- every value is
    reconstructible from the append-only accepted tables -- so they
    deliberately carry no immutable-history trigger. Any audit question routes
    to ``AcceptedKnowledgeRevision`` / ``AcceptedKnowledgeRelationship``, never
    here. See the ADR in
    ``docs/architecture/components/organization-knowledge.md``.
    """

    all_objects = models.Manager()

    class Status(models.TextChoices):
        BUILDING = "building", "Building"
        READY = "ready", "Ready"
        FAILED = "failed", "Failed"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_graph_snapshots",
    )
    snapshot_day = models.DateField()
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.BUILDING,
        db_index=True,
    )
    node_count = models.PositiveIntegerField(default=0)
    edge_count = models.PositiveIntegerField(default=0)
    stats = models.JSONField(default=dict, blank=True)
    built_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-snapshot_day", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization"],
                condition=Q(status="ready"),
                name="ok_graph_snapshot_one_ready",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "status", "-snapshot_day"],
                name="ok_graph_snapshot_state_idx",
            ),
        ]


class KnowledgeGraphNode(TimestampedModel):
    """One admitted concept or entity node inside one graph snapshot.

    A derived row: it is rebuilt from accepted knowledge on every run and is
    deleted when its snapshot is retired or a build fails. ``subject_key`` is
    the deterministic node identity -- ``claim_type:<type>`` for a claim-type
    concept, ``object_type:<type>`` for an overflow cluster that aggregates
    folded entities, ``entity:<object_type>:<subject_ref>`` for an admitted
    entity, ``playbook:<slug>`` for an admitted playbook document and
    ``motion_brief:<brief_ref>`` for an admitted motion brief -- so the five
    namespaces can never collide. ``layout_hints`` is an advisory,
    deterministic rendering hint bag with no consumer yet.
    """

    all_objects = models.Manager()

    class NodeKind(models.TextChoices):
        CONCEPT = "concept", "Concept"
        ENTITY = "entity", "Entity"
        PLAYBOOK = "playbook", "Playbook"
        MOTION_BRIEF = "motion_brief", "Motion brief"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_graph_nodes",
    )
    snapshot = models.ForeignKey(
        KnowledgeGraphSnapshot,
        on_delete=models.CASCADE,
        related_name="nodes",
    )
    node_kind = models.CharField(max_length=20, choices=NodeKind.choices)
    subject_key = models.CharField(max_length=700)
    display_name = models.CharField(max_length=255)
    cluster = models.CharField(max_length=120)
    claim_count = models.PositiveIntegerField(default=0)
    layout_hints = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["node_kind", "subject_key", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["snapshot", "node_kind", "subject_key"],
                name="ok_graph_node_subject_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "snapshot", "node_kind"],
                name="ok_graph_node_kind_idx",
            ),
        ]


class KnowledgeGraphEdge(TimestampedModel):
    """One aggregated accepted relationship between two snapshot nodes.

    A derived row: ``weight`` is the number of accepted relationships of this
    type between the two mapped nodes, and ``evidence_revision_ref`` is a soft
    UUID reference to the most recent accepted evidence revision in that group
    (never a hard FK -- the snapshot must stay a rebuildable read model).
    """

    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_graph_edges",
    )
    snapshot = models.ForeignKey(
        KnowledgeGraphSnapshot,
        on_delete=models.CASCADE,
        related_name="edges",
    )
    source_node = models.ForeignKey(
        KnowledgeGraphNode,
        on_delete=models.CASCADE,
        related_name="outgoing_edges",
    )
    target_node = models.ForeignKey(
        KnowledgeGraphNode,
        on_delete=models.CASCADE,
        related_name="incoming_edges",
    )
    relationship_type = models.CharField(max_length=120)
    evidence_revision_ref = models.UUIDField(null=True, blank=True)
    weight = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["relationship_type", "source_node_id", "target_node_id", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["snapshot", "source_node", "target_node", "relationship_type"],
                name="ok_graph_edge_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "snapshot"],
                name="ok_graph_edge_snapshot_idx",
            ),
        ]


# --- Company Brain (phase 1): tenant-scoped pages, claims, fact values, links, belief events ---
#
# Spec: docs/architecture/company-brain-spec.md. Every row carries ``organization``;
# every cross-row reference is validated to the same organization at save time, and
# the migration adds a fail-closed RLS policy per table. Nothing here replaces the
# accepted-knowledge tables: pages are the readable layer over them.

BRAIN_PAGE_TYPES: tuple[tuple[str, str], ...] = (
    ("company-description", "Company Description"),
    ("org-hierarchy", "Org Hierarchy"),
    ("user", "User"),
    ("product", "Product"),
    ("pricing", "Pricing"),
    ("icp", "ICP"),
    ("persona", "Persona"),
    ("segment", "Segment"),
    ("competitor", "Competitor"),
    ("customer-proof", "Customer Proof"),
    ("positioning", "Positioning"),
    ("messaging", "Messaging"),
    ("battle-card", "Battle Card"),
    ("objection", "Objection"),
    ("voice-and-rules", "Voice and Rules"),
    ("glossary", "Glossary"),
    ("gtm-motion", "GTM Motion"),
    ("talk-track", "Talk Track"),
    ("sequence-pattern", "Sequence Pattern"),
    ("decision", "Decision"),
    ("preference", "Preference"),
    ("open-question", "Open Question"),
    ("conflict", "Conflict"),
    ("outcome", "Outcome"),
    ("goal-metric", "Goal Metric"),
    ("buying-signal", "Buying Signal"),
    ("guardrail", "Guardrail"),
    ("tech-stack", "Tech Stack"),
    ("index", "Index"),
    ("company", "Company"),
    ("account", "Account"),
    ("person", "Person"),
    ("concept", "Concept"),
    ("fact", "Fact"),
    ("play", "Play"),
    ("source", "Source"),
    ("agent", "Agent"),
)
BRAIN_PAGE_TYPE_KEYS = frozenset(key for key, _label in BRAIN_PAGE_TYPES)

# Tier 0 loads on every agent run (spec: Context by moment).
TIER_0_TYPES: frozenset[str] = frozenset({
    "company-description", "icp", "positioning", "guardrail",
    "voice-and-rules", "goal-metric",
})

# Page groups: evergreen (overwrite), learned (needs evidence), log (add-only).
PAGE_GROUPS: dict[str, str] = {
    "company-description": "evergreen", "org-hierarchy": "evergreen",
    "user": "evergreen", "product": "evergreen", "pricing": "evergreen",
    "icp": "evergreen", "persona": "evergreen", "segment": "evergreen",
    "competitor": "evergreen", "customer-proof": "evergreen",
    "positioning": "evergreen", "messaging": "evergreen",
    "battle-card": "evergreen", "objection": "evergreen",
    "voice-and-rules": "evergreen", "glossary": "evergreen",
    "gtm-motion": "learned", "talk-track": "learned", "sequence-pattern": "learned",
    "decision": "log", "preference": "evergreen",
    "open-question": "log", "conflict": "log", "outcome": "log",
    "goal-metric": "evergreen", "buying-signal": "evergreen",
    "guardrail": "evergreen", "tech-stack": "evergreen",
    "index": "evergreen", "company": "evergreen", "account": "evergreen",
    "person": "evergreen", "concept": "evergreen", "fact": "evergreen",
    "play": "learned", "source": "evergreen", "agent": "evergreen",
}

CONFIDENCE_LEVELS: tuple[str, ...] = ("human-stated", "agent-inferred", "unverified")
VISIBILITY_LEVELS: tuple[str, ...] = ("org", "team", "role", "private")

LINK_PREDICATES: tuple[tuple[str, str, str], ...] = (
    ("competes_with", "company-description", "competitor"),
    ("battle_card_for", "battle-card", "competitor"),
    ("targets", "gtm-motion", "icp/persona/segment"),
    ("answers", "talk-track/objection", "persona/objection"),
    ("supersedes", "decision", "replaced page"),
    ("reports_to", "user", "user"),
    ("owns", "user", "any page"),
    ("evidenced_by", "learned page", "raw source"),
    ("conflicts_with", "conflict", "disagreeing pages"),
)

_BRAIN_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,199}$")


class BrainQuerySet(models.QuerySet):
    """Brain reads always name their tenant; an unscoped read has no legitimate caller."""

    def for_organization(self, organization_id):
        if not organization_id:
            raise ValueError("Brain queries require an organization id")
        return self.filter(organization_id=organization_id)


class BrainAppendOnlyQuerySet(BrainQuerySet, ImmutableKnowledgeQuerySet):
    pass


def _require_text(instance, *field_names: str) -> None:
    errors = {
        name: "must contain a non-whitespace value"
        for name in field_names
        if not str(getattr(instance, name, "") or "").strip()
    }
    if errors:
        raise ValidationError(errors)


def _require_same_organization(instance, **related_fields: str) -> None:
    """Each named FK must belong to the row's own organization."""

    errors = {}
    for field_name in related_fields:
        related = (
            getattr(instance, field_name) if getattr(instance, f"{field_name}_id") else None
        )
        if (
            related is not None
            and instance.organization_id
            and related.organization_id != instance.organization_id
        ):
            errors[field_name] = f"{field_name} and row organizations must match"
    if errors:
        raise ValidationError(errors)


class BrainPage(TimestampedModel):
    """One readable page of a tenant's Company Brain."""

    objects = BrainQuerySet.as_manager()
    all_objects = models.Manager()

    class PageType(models.TextChoices):
        COMPANY_DESCRIPTION = "company-description", "Company Description"
        ORG_HIERARCHY = "org-hierarchy", "Org Hierarchy"
        USER = "user", "User"
        PRODUCT = "product", "Product"
        PRICING = "pricing", "Pricing"
        ICP = "icp", "ICP"
        PERSONA = "persona", "Persona"
        SEGMENT = "segment", "Segment"
        COMPETITOR = "competitor", "Competitor"
        CUSTOMER_PROOF = "customer-proof", "Customer Proof"
        POSITIONING = "positioning", "Positioning"
        MESSAGING = "messaging", "Messaging"
        BATTLE_CARD = "battle-card", "Battle Card"
        OBJECTION = "objection", "Objection"
        VOICE_AND_RULES = "voice-and-rules", "Voice and Rules"
        GLOSSARY = "glossary", "Glossary"
        GTM_MOTION = "gtm-motion", "GTM Motion"
        TALK_TRACK = "talk-track", "Talk Track"
        SEQUENCE_PATTERN = "sequence-pattern", "Sequence Pattern"
        DECISION = "decision", "Decision"
        PREFERENCE = "preference", "Preference"
        OPEN_QUESTION = "open-question", "Open Question"
        CONFLICT = "conflict", "Conflict"
        OUTCOME = "outcome", "Outcome"
        GOAL_METRIC = "goal-metric", "Goal Metric"
        BUYING_SIGNAL = "buying-signal", "Buying Signal"
        GUARDRAIL = "guardrail", "Guardrail"
        TECH_STACK = "tech-stack", "Tech Stack"
        INDEX = "index", "Index"
        COMPANY = "company", "Company"
        ACCOUNT = "account", "Account"
        PERSON = "person", "Person"
        CONCEPT = "concept", "Concept"
        FACT = "fact", "Fact"
        PLAY = "play", "Play"
        SOURCE = "source", "Source"
        AGENT = "agent", "Agent"

    class Status(models.TextChoices):
        ACCEPTED = "accepted", "Accepted"
        PROPOSED = "proposed", "Proposed"
        OPEN = "open", "Open"

    class AuthorKind(models.TextChoices):
        AGENT = "agent", "Agent"
        MEMBER = "member", "Member"
        SYSTEM = "system", "System"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="brain_pages",
    )
    page_type = models.CharField(max_length=20, choices=PageType.choices)
    title = models.CharField(max_length=255)
    slug = models.CharField(max_length=200)
    business_metadata = models.JSONField(null=True, blank=True, default=None)
    body = models.TextField(default="", blank=True)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PROPOSED
    )
    as_of = models.DateTimeField()
    author_kind = models.CharField(max_length=20, choices=AuthorKind.choices)
    author_ref = models.CharField(max_length=255, blank=True)
    # Soft pointer (no FK) to the accepted projection a backfilled page was built
    # from; the page keeps its identity if that projection is later retracted.
    source_projection_id = models.UUIDField(null=True, blank=True)
    # Filing state: "" means the page has no home yet and is listed under
    # "needs a home" until a person files it.
    folder = models.CharField(max_length=100, default="", blank=True)
    # How this page's subject relates to the tenant, as a list of
    # ``{role, valid_from, valid_to, source_ref, status}`` (see ``brain_ontology``).
    # ``None`` means no role was ever recorded; only an accepted role serves a read.
    roles = models.JSONField(null=True, blank=True, default=None)
    # Open attributes of the subject (segment, geography, size, ``aliases``). ``None``
    # means none were recorded.
    facets = models.JSONField(null=True, blank=True, default=None)
    # --- Spec frontmatter ---
    source_refs = models.JSONField(null=True, blank=True, default=None)

    confidence = models.CharField(max_length=20, blank=True, default="")
    last_verified = models.DateField(null=True, blank=True)
    review_ttl = models.PositiveIntegerField(null=True, blank=True)
    visibility = models.CharField(max_length=20, blank=True, default="org")
    # The target a non-``org`` visibility level resolves against. A level is not
    # an audience: ``team`` needs a declared team key and ``role`` needs names
    # from the declared role vocabulary, and a level whose target does not
    # resolve is refused rather than widened to ``org`` (D50 clause 4).
    visibility_team_key = models.CharField(max_length=100, blank=True, default="")
    visibility_roles = models.JSONField(null=True, blank=True, default=None)
    # The always-on mark a person ticks on the review card. Type alone cannot
    # choose the core: the one client bundle on record holds 41 core-type pages
    # and 30 of them are dated ``goal-metric`` rows, so "every Tier 0 type" loads 30
    # dated metric pages on every run (D50 clause 2(v), brain-core-pack.md).
    always_on = models.BooleanField(default=False)
    supersedes = models.CharField(max_length=200, blank=True, default="")
    page_group = models.CharField(max_length=20, blank=True, default="evergreen")
    # Why this page stopped being knowledge, and who retired it. Set only when the page
    # leaves serving (status "open"); an accepted page's retirement writes no revision and
    # a withdrawn draft writes no review decision, so these two columns are the whole
    # record and they must name the reason and the actor.
    retired_reason = models.TextField(blank=True, default="")
    retired_by = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        ordering = ["page_type", "slug", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "slug"], name="ok_brain_page_slug_uniq"
            ),
            models.UniqueConstraint(
                fields=["organization", "source_projection_id"],
                condition=Q(source_projection_id__isnull=False),
                name="ok_brain_page_projection_uniq",
            ),
            models.CheckConstraint(
                condition=Q(page_type__in=sorted(BRAIN_PAGE_TYPE_KEYS)),
                name="ok_brain_page_type_valid",
            ),
            models.CheckConstraint(
                condition=Q(status__in=["accepted", "proposed", "open"]),
                name="ok_brain_page_status_valid",
            ),
            models.CheckConstraint(
                condition=Q(author_kind__in=["agent", "member", "system"]),
                name="ok_brain_page_author_kind_valid",
            ),
            models.CheckConstraint(
                condition=~Q(title="") & ~Q(slug=""),
                name="ok_brain_page_title_slug_nonempty",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "page_type", "status"],
                name="ok_brain_page_state_idx",
            ),
        ]

    def clean(self):
        from .business_pages import parse_metadata
        parse_metadata(self.business_metadata)
        _require_text(self, "title", "slug")
        if not _BRAIN_SLUG.fullmatch(self.slug or ""):
            raise ValidationError(
                {"slug": "must be lowercase letters, digits and hyphens"}
            )
        if self.folder and not _BRAIN_SLUG.fullmatch(self.folder):
            raise ValidationError(
                {"folder": "must be lowercase letters, digits and hyphens"}
            )
        try:
            self.roles = normalize_roles(self.roles)
        except OntologyError as exc:
            raise ValidationError({"roles": str(exc)}) from exc
        if self.facets is not None and not isinstance(self.facets, dict):
            raise ValidationError({"facets": "must be an object"})

    def save(self, *args, **kwargs):
        self.title = str(self.title or "").strip()
        self.slug = str(self.slug or "").strip()
        self.folder = str(self.folder or "").strip()
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise KnowledgeMutationError("BrainPage rows are retained, not hard-deleted")


class BrainClaim(TimestampedModel):
    """One statement on a page, carrying its own receipt (source, date, confidence)."""

    objects = BrainQuerySet.as_manager()
    all_objects = models.Manager()

    class Status(models.TextChoices):
        ACCEPTED = "accepted", "Accepted"
        PROPOSED = "proposed", "Proposed"
        # An outdated fact a person chose to retire. Every read path serves
        # ``accepted`` only, so a retired claim leaves recall without any read change.
        RETIRED = "retired", "Retired"

    class Confidence(models.TextChoices):
        NOT_ASSESSED = "", "Not assessed"
        HIGH = "high", "High"
        MEDIUM = "medium", "Medium"
        LOW = "low", "Low"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="brain_claims",
    )
    page = models.ForeignKey(
        BrainPage, on_delete=models.CASCADE, related_name="claims"
    )
    text = models.TextField()
    source_ref = models.CharField(max_length=512)
    observed_at = models.DateTimeField()
    confidence = models.CharField(
        max_length=10, choices=Confidence.choices, default="", blank=True
    )
    # Soft pointer to the accepted revision a backfilled claim was copied from.
    source_revision_id = models.UUIDField(null=True, blank=True)
    # An agent can only propose: a claim counts as knowledge once a person accepts it.
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PROPOSED
    )
    # A new fact that says it replaces an older one points at it. The pointer alone
    # changes nothing: the old claim leaves recall only when an admin accepts the
    # retirement (``brain_supersede.decide_retirement``).
    supersedes_claim = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="superseded_by",
    )
    retired_by = models.CharField(max_length=255, default="", blank=True)
    retired_at = models.DateTimeField(null=True, blank=True)
    retired_reason = models.TextField(default="", blank=True)

    class Meta:
        ordering = ["page", "observed_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "source_revision_id"],
                condition=Q(source_revision_id__isnull=False),
                name="ok_brain_claim_revision_uniq",
            ),
            models.CheckConstraint(
                condition=Q(confidence__in=["", "high", "medium", "low"]),
                name="ok_brain_claim_confidence_valid",
            ),
            models.CheckConstraint(
                condition=Q(status__in=["accepted", "proposed", "retired"]),
                name="ok_brain_claim_status_valid",
            ),
            models.CheckConstraint(
                condition=~Q(text="") & ~Q(source_ref=""),
                name="ok_brain_claim_text_source_nonempty",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "page", "observed_at"],
                name="ok_brain_claim_page_idx",
            ),
            models.Index(
                fields=["organization", "status"], name="ok_brain_claim_status_idx"
            ),
        ]

    def clean(self):
        _require_text(self, "text", "source_ref")
        _require_same_organization(self, page="page")

    def save(self, *args, **kwargs):
        self.text = str(self.text or "").strip()
        self.source_ref = str(self.source_ref or "").strip()
        self.full_clean()
        return super().save(*args, **kwargs)


class BrainFactValue(ImmutableKnowledgeRecord):
    """One version of a fact page's headline value; history is never edited."""

    objects = BrainAppendOnlyQuerySet.as_manager()
    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="brain_fact_values",
    )
    page = models.ForeignKey(
        BrainPage, on_delete=models.CASCADE, related_name="fact_values"
    )
    version = models.PositiveIntegerField()
    value = models.TextField()
    as_of = models.DateTimeField()
    # Why the value moved from the previous version ("three deals closed under the old number").
    rationale = models.TextField(default="", blank=True)

    class Meta:
        ordering = ["page", "version"]
        constraints = [
            models.UniqueConstraint(
                fields=["page", "version"], name="ok_brain_fact_value_version_uniq"
            ),
            models.CheckConstraint(
                condition=Q(version__gte=1), name="ok_brain_fact_value_version_pos"
            ),
            models.CheckConstraint(
                condition=~Q(value=""), name="ok_brain_fact_value_nonempty"
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "page", "-version"],
                name="ok_brain_fact_value_idx",
            ),
        ]

    def clean(self):
        _require_text(self, "value")
        _require_same_organization(self, page="page")
        if self.page_id and self.page.page_type != BrainPage.PageType.FACT:
            raise ValidationError({"page": "fact values belong to fact pages"})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class BrainLink(TimestampedModel):
    """A directed link between two pages in one tenant, with the anchor text that made it."""

    objects = BrainQuerySet.as_manager()
    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="brain_links",
    )
    source_page = models.ForeignKey(
        BrainPage, on_delete=models.CASCADE, related_name="outgoing_links"
    )
    target_page = models.ForeignKey(
        BrainPage, on_delete=models.CASCADE, related_name="incoming_links"
    )
    anchor_text = models.CharField(max_length=255)
    # Typed relationship (``brain_ontology.CORE_PREDICATES``). Null is an untyped
    # wikilink, which keeps loading exactly as before. A ``tenant:`` predicate is stored
    # as its core parent here and keeps its own name in ``predicate_label``.
    predicate = models.CharField(max_length=40, null=True, blank=True, default=None)
    predicate_label = models.CharField(max_length=80, null=True, blank=True, default=None)
    as_of = models.DateTimeField(null=True, blank=True)
    valid_to = models.DateTimeField(null=True, blank=True)
    confidence = models.CharField(max_length=10, null=True, blank=True, default=None)
    status = models.CharField(max_length=20, null=True, blank=True, default=None)

    class Meta:
        ordering = ["source_page", "target_page", "anchor_text"]
        constraints = [
            models.UniqueConstraint(
                fields=["source_page", "target_page", "anchor_text"],
                name="ok_brain_link_identity_uniq",
            ),
            models.CheckConstraint(
                condition=~Q(anchor_text=""), name="ok_brain_link_anchor_nonempty"
            ),
            models.CheckConstraint(
                condition=Q(predicate__isnull=True) | Q(predicate__in=list(CORE_PREDICATES)),
                name="ok_brain_link_predicate_core",
            ),
            models.CheckConstraint(
                condition=Q(status__isnull=True) | Q(status__in=list(LINK_STATUSES)),
                name="ok_brain_link_status_valid",
            ),
            models.CheckConstraint(
                condition=Q(confidence__isnull=True) | Q(confidence__in=list(LINK_CONFIDENCES)),
                name="ok_brain_link_confidence_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "target_page"], name="ok_brain_link_target_idx"
            ),
        ]

    def clean(self):
        _require_text(self, "anchor_text")
        _require_same_organization(self, source_page="source_page", target_page="target_page")
        if self.predicate is not None and self.predicate not in CORE_PREDICATES:
            raise ValidationError(
                {"predicate": f"unknown predicate {self.predicate!r}; store the core parent"}
            )
        if self.valid_to and self.as_of and self.valid_to < self.as_of:
            raise ValidationError({"valid_to": "valid_to must not be before as_of"})

    def save(self, *args, **kwargs):
        self.anchor_text = str(self.anchor_text or "").strip()
        self.full_clean()
        return super().save(*args, **kwargs)


class BrainBeliefEvent(ImmutableKnowledgeRecord):
    """One step of a fact's chain of belief: evidence, fact, action, outcome."""

    objects = BrainAppendOnlyQuerySet.as_manager()
    all_objects = models.Manager()

    class Kind(models.TextChoices):
        EVIDENCE = "evidence", "Evidence"
        FACT = "fact", "Fact"
        ACTION = "action", "Action"
        OUTCOME = "outcome", "Outcome"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="brain_belief_events",
    )
    page = models.ForeignKey(
        BrainPage, on_delete=models.CASCADE, related_name="belief_events"
    )
    sequence = models.PositiveIntegerField()
    kind = models.CharField(max_length=20, choices=Kind.choices)
    summary = models.TextField()
    # Reference to the record behind the step (receipt, source, outcome observation).
    ref = models.CharField(max_length=512, blank=True)
    occurred_at = models.DateTimeField()

    class Meta:
        ordering = ["page", "sequence"]
        constraints = [
            models.UniqueConstraint(
                fields=["page", "sequence"], name="ok_brain_belief_sequence_uniq"
            ),
            models.CheckConstraint(
                condition=Q(kind__in=["evidence", "fact", "action", "outcome"]),
                name="ok_brain_belief_kind_valid",
            ),
            models.CheckConstraint(
                condition=Q(sequence__gte=1), name="ok_brain_belief_sequence_pos"
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "page", "sequence"],
                name="ok_brain_belief_page_idx",
            ),
        ]

    def clean(self):
        _require_text(self, "summary")
        _require_same_organization(self, page="page")

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class BrainCorePackException(TimestampedModel):
    """A recorded grant admitting one organization's core over its token cap.

    The exception path is a grant, not a flag (D50 clause 6): organization,
    measured size, the cap at grant, reason, approver (a human identity),
    ``granted_at``, ``expires_at`` and an audit reference are all required, and
    a row missing any of them is refused by
    ``brain_core_pack.record_exception``. It is enforced at accept and at read;
    absent or expired, accept refuses again.
    """

    objects = BrainQuerySet.as_manager()
    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="brain_core_pack_exceptions",
    )
    measured_tokens = models.PositiveIntegerField()
    cap_at_grant = models.PositiveIntegerField()
    reason = models.TextField()
    approver = models.CharField(max_length=255)
    granted_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    audit_ref = models.CharField(max_length=255)

    class Meta:
        ordering = ["-granted_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=~Q(reason=""),
                name="ok_brain_core_exception_reason_nonempty",
            ),
            models.CheckConstraint(
                condition=~Q(approver=""),
                name="ok_brain_core_exception_approver_nonempty",
            ),
            models.CheckConstraint(
                condition=~Q(audit_ref=""),
                name="ok_brain_core_exception_audit_nonempty",
            ),
            models.CheckConstraint(
                condition=Q(measured_tokens__gt=0) & Q(cap_at_grant__gt=0),
                name="ok_brain_core_exception_sizes_positive",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "expires_at"],
                name="ok_brain_core_exc_expiry_idx",
            ),
        ]

    def is_live(self, *, at: datetime | None = None) -> bool:
        """A grant applies only while every field is present and it has not expired."""

        moment = at or timezone.now()
        if not (
            str(self.reason or "").strip()
            and str(self.approver or "").strip()
            and str(self.audit_ref or "").strip()
        ):
            return False
        if not self.measured_tokens or not self.cap_at_grant:
            return False
        return bool(self.expires_at and self.expires_at > moment)


class BrainPageRevision(ImmutableKnowledgeRecord):
    """One accepted version of a page: written by every acceptance, never edited.

    ``claims`` freezes the accepted claims as they stood at acceptance, so the
    history of what the company believed survives later claim changes.
    """

    objects = BrainAppendOnlyQuerySet.as_manager()
    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="brain_page_revisions",
    )
    page = models.ForeignKey(
        BrainPage, on_delete=models.CASCADE, related_name="revisions"
    )
    version = models.PositiveIntegerField()
    page_type = models.CharField(max_length=20)
    title = models.CharField(max_length=255)
    source_state = models.JSONField(null=True, blank=True, default=None)
    business_metadata = models.JSONField(null=True, blank=True, default=None)
    body = models.TextField(default="", blank=True)
    as_of = models.DateTimeField()
    claims = models.JSONField(default=list, blank=True)
    accepted_by = models.CharField(max_length=255)
    # Why this version exists: the editor's reason, or "restored from version N".
    # Empty for a first acceptance.
    reason = models.TextField(default="", blank=True)

    class Meta:
        ordering = ["page", "version"]
        constraints = [
            models.UniqueConstraint(
                fields=["page", "version"], name="ok_brain_page_revision_version_uniq"
            ),
            models.CheckConstraint(
                condition=Q(version__gte=1), name="ok_brain_page_revision_version_pos"
            ),
            models.CheckConstraint(
                condition=~Q(accepted_by=""), name="ok_brain_page_revision_actor_nonempty"
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "page", "-version"],
                name="ok_brain_page_revision_idx",
            ),
        ]

    def clean(self):
        from .business_pages import parse_metadata
        parse_metadata(self.business_metadata)
        from .brain_edit_content import SourceState
        if self.source_state is not None:
            SourceState.model_validate(self.source_state)
        _require_text(self, "accepted_by", "title")
        _require_same_organization(self, page="page")

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class BrainPageEdit(TimestampedModel):
    """A proposed edit to an accepted page: a pending revision, not yet knowledge.

    It never changes the page. Only a person accepting it through
    ``brain_review.accept(edit_id=...)`` writes the revision, links it here and
    flips the status; the proposer cannot.
    """

    objects = BrainQuerySet.as_manager()
    all_objects = models.Manager()

    class Status(models.TextChoices):
        PROPOSED = "proposed", "Proposed"
        ACCEPTED = "accepted", "Accepted"
        DISMISSED = "dismissed", "Dismissed"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="brain_page_edits",
    )
    page = models.ForeignKey(
        BrainPage, on_delete=models.CASCADE, related_name="edits"
    )
    title = models.CharField(max_length=255)
    body = models.TextField(default="", blank=True)
    base_source_state = models.JSONField(null=True, blank=True, default=None)
    proposed_source_state = models.JSONField(null=True, blank=True, default=None)
    reconcile_hash = models.CharField(max_length=64, blank=True, default="")
    reason = models.TextField()
    proposed_by = models.CharField(max_length=255)
    # The revision version the editor saw; a stale edit is refused at acceptance.
    base_version = models.PositiveIntegerField()
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PROPOSED
    )
    decided_by = models.CharField(max_length=255, default="", blank=True)
    revision = models.ForeignKey(
        BrainPageRevision,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="source_edits",
    )

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=["proposed", "accepted", "dismissed"]),
                name="ok_brain_page_edit_status_valid",
            ),
            models.CheckConstraint(
                condition=~Q(title="") & ~Q(reason="") & ~Q(proposed_by=""),
                name="ok_brain_page_edit_fields_nonempty",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "page", "status"],
                name="ok_brain_page_edit_idx",
            ),
        ]

    def clean(self):
        from .brain_edit_content import SourceState
        for value in (self.base_source_state, self.proposed_source_state):
            if value is not None:
                SourceState.model_validate(value)
        _require_text(self, "title", "reason", "proposed_by")
        _require_same_organization(self, page="page")

    def save(self, *args, **kwargs):
        self.title = str(self.title or "").strip()
        self.reason = str(self.reason or "").strip()
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise KnowledgeMutationError("BrainPageEdit rows are retained, not hard-deleted")


class BrainReviewDecision(ImmutableKnowledgeRecord):
    """A person's answer to one proposal (a page, or one claim on an accepted page).

    A proposal is pending until this row exists. Accepting links the revision the
    acceptance wrote; dismissing keeps the proposed row and records who and why.
    """

    objects = BrainAppendOnlyQuerySet.as_manager()
    all_objects = models.Manager()

    class Outcome(models.TextChoices):
        ACCEPTED = "accepted", "Accepted"
        DISMISSED = "dismissed", "Dismissed"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="brain_review_decisions",
    )
    page = models.ForeignKey(
        BrainPage, on_delete=models.CASCADE, related_name="review_decisions"
    )
    # Null for a decision on the page itself.
    claim = models.ForeignKey(
        BrainClaim,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="review_decisions",
    )
    outcome = models.CharField(max_length=20, choices=Outcome.choices)
    actor_id = models.CharField(max_length=255)
    reason = models.TextField(default="", blank=True)
    revision = models.ForeignKey(
        BrainPageRevision,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="review_decisions",
    )

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["page"],
                condition=Q(claim__isnull=True),
                name="ok_brain_decision_page_uniq",
            ),
            models.UniqueConstraint(
                fields=["claim"],
                condition=Q(claim__isnull=False),
                name="ok_brain_decision_claim_uniq",
            ),
            models.CheckConstraint(
                condition=Q(outcome__in=["accepted", "dismissed"]),
                name="ok_brain_decision_outcome_valid",
            ),
            models.CheckConstraint(
                condition=~Q(actor_id=""), name="ok_brain_decision_actor_nonempty"
            ),
            models.CheckConstraint(
                condition=Q(outcome="dismissed", revision__isnull=True)
                | Q(outcome="accepted", revision__isnull=False),
                name="ok_brain_decision_revision_matches_outcome",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "created_at"], name="ok_brain_decision_org_idx"
            ),
        ]

    def clean(self):
        _require_text(self, "actor_id")
        _require_same_organization(
            self, page="page", claim="claim", revision="revision"
        )
        if self.claim_id and self.claim.page_id != self.page_id:
            raise ValidationError({"claim": "claim must belong to the decided page"})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class KnowledgeLibraryVersion(models.Model):
    """One row per organization: the monotonic version of its knowledge library.

    Written ONLY by the database trigger installed by migration 0024 (and by the
    idempotent installer that covers model-built test databases). The catalog
    guard reads this single row instead of aggregating the nineteen guarded
    tables, so the cost of proving a library did not move is constant.

    ``next_deadline`` is the earliest future ``valid_until``/``retention_until``
    among the organization's guarded rows. It exists because two guard columns
    are time-bearing: a deadline can pass with no write at all, and the old
    aggregate noticed that. The trigger recomputes it on every write to those
    two tables; a read treats ``now >= next_deadline`` as a library change.
    """

    all_objects = models.Manager()

    # One row per organization: the organization is the primary key.
    organization = models.OneToOneField(
        "users.Organization",
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="knowledge_library_version",
    )
    version = models.BigIntegerField(default=0)
    next_deadline = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["organization"]


from .governance_models import (  # noqa: E402  (Django model registration)
    KnowledgeAccessGrantAssignment,
    KnowledgeAccessPolicy,
    KnowledgeEffectLedgerEntry,
    KnowledgeIdentityProjection,
    KnowledgeIdentityRevision,
    KnowledgeOutcomeObservation,
)
from .playbook import (  # noqa: E402  (Django model registration)
    Brief,
    Playbook,
    PlaybookSlot,
    PlaybookSourceBinding,
)


__all__ = [
    "AcceptedKnowledgeInvalidation",
    "AcceptedKnowledgeProjection",
    "AcceptedKnowledgeRelationship",
    "AcceptedKnowledgeRetraction",
    "AcceptedKnowledgeRevision",
    "BRAIN_PAGE_TYPES",
    "BRAIN_PAGE_TYPE_KEYS",
    "BrainBeliefEvent",
    "BrainClaim",
    "BrainFactValue",
    "BrainLink",
    "BrainPage",
    "BrainPageEdit",
    "BrainPageRevision",
    "BrainReviewDecision",
    "BrainQuerySet",
    "Brief",
    "ImmutableKnowledgeQuerySet",
    "KnowledgeAccessReceipt",
    "KnowledgeClaimUsageRollup",
    "KnowledgeGraphSnapshot",
    "KnowledgeGraphNode",
    "KnowledgeGraphEdge",
    "KnowledgeAccessGrantAssignment",
    "KnowledgeAccessPolicy",
    "KnowledgeCandidate",
    "KnowledgeEffectLedgerEntry",
    "KnowledgeEvidence",
    "KnowledgeInvalidation",
    "KnowledgeIdentityProjection",
    "KnowledgeIdentityRevision",
    "KnowledgeLibraryVersion",
    "KnowledgeMaintenanceDecision",
    "KnowledgeMaintenanceProposal",
    "KnowledgeMutationError",
    "KnowledgeObject",
    "KnowledgeObjectTypeLabel",
    "KnowledgeOutcomeObservation",
    "KnowledgeRelationship",
    "KnowledgeRevision",
    "KnowledgeTombstone",
    "KnowledgeTriageAnnotation",
    "Playbook",
    "PlaybookSlot",
    "PlaybookSourceBinding",
    "normalize_anchor_refs",
]
