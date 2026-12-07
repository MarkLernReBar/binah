"""Context Profiles models."""

from __future__ import annotations

import uuid
from copy import deepcopy

from django.contrib.auth.models import User
from django.db import models, transaction

from tenancy.connection_manager import current_tenant_db_alias


def default_launch_requirements() -> dict:
    """Return the sole launch-time knowledge binding for new agent profiles."""

    return {
        "schema_version": "context-profile-launch.v2",
        "required_context_source_keys": ["organization_knowledge"],
        "knowledge_context": {
            "interface_identity": ("organization_knowledge.knowledge.operational-context"),
            "version": "v1",
            "operation": "prepare_context",
            "intent": "Use accepted, cited organization knowledge.",
            "evidence_policy": {
                "accepted_only": True,
                "include_predictions": False,
            },
            "time_horizon_seconds": 86_400,
            "budgets": {
                "max_objects": 100,
                "max_depth": 3,
                "max_live_reads": 8,
                "max_latency_ms": 10_000,
                "max_cost_usd": 1.0,
                "max_context_tokens": 12_000,
            },
            "source_weights": {},
        },
    }


def default_dimension_filters() -> dict:
    """Return the closed profile lens used to select relevant knowledge."""

    return {
        "include": {},
        "exclude": {},
        "inherit_unscoped": True,
    }


def default_source_rules() -> dict:
    """Return source eligibility, requirement, suppression, and weight rules."""

    return {
        "eligible": [],
        "required": [],
        "suppressed": [],
        "weights": {},
    }


def default_conflict_policy() -> dict:
    """Return deterministic conflict handling for one Context Profile."""

    return {
        "on_unresolved": "return_partial",
        "precedence": ["freshness", "weight"],
    }


class ContextProfileContractConflict(RuntimeError):
    """A stale writer attempted to replace an already changed contract field."""


class ContextProfile(models.Model):
    """
    Org-scoped GTM/context profile used to guide agent context packs.

    The storage name is Django's default (``context_profiles_contextprofile``)
    rather than the source tree's ``ai_learning_context_profile``. That literal
    was a v2 -> v3 compatibility shim for a database in which the table had
    already existed under the old app; this tree has no such history, and a
    table named after an app that does not exist here is a trap for the next
    reader rather than a compatibility surface. See ``AGENTS.md``.
    """

    PROFILE_TYPES = [
        ("motion", "Motion"),
        ("offering", "Offering"),
        ("brand", "Brand"),
        ("segment", "Segment"),
        ("persona", "Persona"),
        ("general", "General"),
    ]

    CONTRACT_FIELDS = (
        "name",
        "slug",
        "description",
        "profile_type",
        "applies_to_surfaces",
        "applies_to_engines",
        "launch_requirements",
        "dimension_filters",
        "source_rules",
        "conflict_policy",
        "instructions",
        "constraints",
        "source_overrides",
        "metadata",
        "is_default",
        "is_active",
    )

    # ``name`` belongs to the stored contract: baseline wire/hash and
    # custom-name refusal consumers read ``CONTRACT_FIELDS``. It is display-only
    # for revision purposes, so only the version comparison below excludes it.
    CONTRACT_VERSION_FIELDS = tuple(
        field for field in CONTRACT_FIELDS if field != "name"
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="context_profiles",
    )
    name = models.CharField(max_length=160)
    slug = models.SlugField(max_length=180)
    description = models.TextField(blank=True)
    profile_type = models.CharField(max_length=32, choices=PROFILE_TYPES, default="general")

    applies_to_surfaces = models.JSONField(
        default=list,
        blank=True,
        help_text="Agent surfaces this profile can guide, e.g. sequence_builder/content_generation.",
    )
    applies_to_engines = models.JSONField(
        default=list,
        blank=True,
        help_text="Command Center engines this profile can guide; empty applies to all engines.",
    )
    launch_requirements = models.JSONField(
        default=default_launch_requirements,
        help_text=("Closed Organization Knowledge context requirements used by launch readiness."),
    )
    contract_version = models.PositiveIntegerField(default=1)
    dimension_filters = models.JSONField(
        default=default_dimension_filters,
        help_text=(
            "Closed include/exclude dimension lens. Empty dimensions inherit only "
            "unscoped knowledge attached to explicit runtime anchors."
        ),
    )
    source_rules = models.JSONField(
        default=default_source_rules,
        help_text="Closed eligible/required/suppressed source rules and deterministic weights.",
    )
    conflict_policy = models.JSONField(
        default=default_conflict_policy,
        help_text=(
            "Closed precedence and disposition for accepted claims carrying explicit "
            "contradiction references. Additive claims are not treated as conflicts."
        ),
    )
    instructions = models.TextField(blank=True)
    constraints = models.JSONField(default=dict, blank=True)
    source_overrides = models.JSONField(default=dict, blank=True)
    metadata = models.JSONField(default=dict, blank=True)

    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_context_profiles",
    )
    updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_context_profiles",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-is_default", "name"]
        indexes = [
            models.Index(fields=["organization", "slug"], name="ctxprof_org_slug_idx"),
            models.Index(
                fields=["organization", "is_default"],
                name="ctxprof_org_default_idx",
            ),
            models.Index(
                fields=["organization", "is_active"],
                name="ctxprof_org_active_idx",
            ),
            models.Index(fields=["profile_type"], name="ctxprof_type_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "slug"],
                name="unique_context_profile_slug_per_org",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.organization_id} - {self.name}"

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._remember_contract_snapshot()
        return instance

    def refresh_from_db(self, *args, **kwargs):
        super().refresh_from_db(*args, **kwargs)
        self._remember_contract_snapshot()

    def _remember_contract_snapshot(self) -> None:
        deferred = self.get_deferred_fields()
        self._loaded_contract_values = {
            field: deepcopy(getattr(self, field))
            for field in self.CONTRACT_FIELDS
            if field not in deferred
        }
        if "contract_version" not in deferred:
            self._loaded_contract_version = self.contract_version

    def save(self, *args, **kwargs):
        manager = getattr(ContextProfile, "all_objects", ContextProfile._base_manager)
        update_fields = kwargs.get("update_fields")
        # Contract (19)/(5): this atomic, the SELECT FOR UPDATE below and the
        # eventual super().save() must be ONE alias, or the contract_version
        # lost-update guard stops serializing and ContextProfileContractConflict
        # is never raised. Binding condition 46: the FK reference into the pinned
        # users partition is affirmatively permitted by (29) and is NOT
        # decomposed as an (18) cross-alias block.
        with transaction.atomic(using=current_tenant_db_alias()):
            if self.pk and not self._state.adding:
                previous = (
                    manager.select_for_update()
                    .filter(pk=self.pk)
                    .only("contract_version", *self.CONTRACT_FIELDS)
                    .first()
                )
                loaded_values = getattr(self, "_loaded_contract_values", {})
                loaded_version = getattr(
                    self,
                    "_loaded_contract_version",
                    self.contract_version,
                )
                if previous is not None and loaded_version != previous.contract_version:
                    if set(loaded_values) != set(self.CONTRACT_FIELDS):
                        raise ContextProfileContractConflict(
                            "Cannot safely merge a deferred stale Context Profile contract."
                        )
                    writer_changes = {
                        field
                        for field, loaded_value in loaded_values.items()
                        if getattr(self, field) != loaded_value
                    }
                    concurrent_changes = {
                        field
                        for field, loaded_value in loaded_values.items()
                        if getattr(previous, field) != loaded_value
                    }
                    if writer_changes & concurrent_changes:
                        raise ContextProfileContractConflict(
                            "Context Profile contract changed while it was being edited."
                        )
                    for field in concurrent_changes:
                        setattr(self, field, deepcopy(getattr(previous, field)))
                if previous is not None and any(
                    getattr(previous, field) != getattr(self, field)
                    for field in self.CONTRACT_VERSION_FIELDS
                ):
                    self.contract_version = previous.contract_version + 1
                    if update_fields is not None:
                        kwargs["update_fields"] = set(update_fields) | {"contract_version"}
            if self.is_default:
                manager.filter(
                    organization=self.organization,
                    is_default=True,
                ).exclude(
                    id=self.id
                ).update(is_default=False)
            super().save(*args, **kwargs)
            self._remember_contract_snapshot()

    def to_context_pack_source(self) -> dict:
        return {
            "id": str(self.id),
            "slug": self.slug,
            "name": self.name,
            "profile_type": self.profile_type,
            "description": self.description,
            "applies_to_surfaces": self.applies_to_surfaces or [],
            "applies_to_engines": self.applies_to_engines or [],
            "contract_version": self.contract_version,
            "dimension_filters": self.dimension_filters or default_dimension_filters(),
            "source_rules": self.source_rules or default_source_rules(),
            "conflict_policy": self.conflict_policy or default_conflict_policy(),
            "instructions": self.instructions,
            "constraints": self.constraints or {},
            "source_overrides": self.source_overrides or {},
            "metadata": self.metadata or {},
        }
