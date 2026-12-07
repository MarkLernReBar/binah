"""Durable Command Center engine runtime and audit records."""

from __future__ import annotations

from uuid import uuid4

from django.conf import settings
from django.db import models

from core.models import TimestampedModel


class ImmutableAuthorityError(ValueError):
    """Raised when audited authorization material is rewritten."""


INTEGRATION_MAPPING_ROW_VERSION_FIELDS = frozenset(
    {
        "organization",
        "organization_id",
        "engine_key",
        "provider_key",
        "object_type",
        "mapping_key",
        "direction",
        "source_field",
        "canonical_field",
        "provider_field",
        "required",
        "transform",
        "validation",
        "version",
    }
)


class ReferencedIntegrationFieldMappingQuerySet(models.QuerySet):
    """Protect mapping row-version content once an immutable bundle references it."""

    def _raise_if_referenced(self, fields) -> None:
        protected = INTEGRATION_MAPPING_ROW_VERSION_FIELDS.intersection(fields)
        if protected and self.filter(mapping_bundle_memberships__isnull=False).exists():
            raise ImmutableAuthorityError(
                "Referenced IntegrationFieldMapping row-version fields are immutable: "
                + ", ".join(sorted(protected))
            )

    def update(self, **kwargs):
        self._raise_if_referenced(kwargs)
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        referenced = self.model._base_manager.filter(
            pk__in=[obj.pk for obj in objs],
            mapping_bundle_memberships__isnull=False,
        )
        protected = INTEGRATION_MAPPING_ROW_VERSION_FIELDS.intersection(fields)
        if protected and referenced.exists():
            raise ImmutableAuthorityError(
                "Referenced IntegrationFieldMapping row-version fields are immutable: "
                + ", ".join(sorted(protected))
            )
        return super().bulk_update(objs, fields, batch_size=batch_size)


class ImmutableMappingBundleQuerySet(models.QuerySet):
    """Reject rewrites and direct deletion of immutable mapping-bundle evidence."""

    def bulk_create(self, objs, batch_size=None, ignore_conflicts=False, **kwargs):
        raise ImmutableAuthorityError(
            "Mapping bundle revision evidence requires the guarded compiler"
        )

    def update(self, **kwargs):
        if kwargs:
            raise ImmutableAuthorityError("Mapping bundle revision evidence is immutable")
        return 0

    def bulk_update(self, objs, fields, batch_size=None):
        if fields:
            raise ImmutableAuthorityError("Mapping bundle revision evidence is immutable")
        return 0

    def delete(self):
        raise ImmutableAuthorityError("Mapping bundle revision evidence is immutable")


class MappingBundleActivationQuerySet(models.QuerySet):
    """Force active-pointer transitions through the guarded integration service."""

    def bulk_create(self, objs, batch_size=None, ignore_conflicts=False, **kwargs):
        raise ImmutableAuthorityError(
            "IntegrationMappingBundleActivation requires a guarded transition"
        )

    def update(self, **kwargs):
        if kwargs:
            raise ImmutableAuthorityError(
                "IntegrationMappingBundleActivation requires a guarded transition"
            )
        return 0

    def bulk_update(self, objs, fields, batch_size=None):
        if fields:
            raise ImmutableAuthorityError(
                "IntegrationMappingBundleActivation requires a guarded transition"
            )
        return 0

    def delete(self):
        raise ImmutableAuthorityError(
            "IntegrationMappingBundleActivation cannot be deleted directly"
        )


class ImmutableMappingGraphQuerySet(models.QuerySet):
    """Reject rewrites and direct deletion of immutable CRM graph authority."""

    def bulk_create(self, objs, batch_size=None, ignore_conflicts=False, **kwargs):
        raise ImmutableAuthorityError(
            "IntegrationMappingGraphRevision requires the guarded compiler"
        )

    def update(self, **kwargs):
        if kwargs:
            raise ImmutableAuthorityError("IntegrationMappingGraphRevision rows are immutable")
        return 0

    def bulk_update(self, objs, fields, batch_size=None):
        if fields:
            raise ImmutableAuthorityError("IntegrationMappingGraphRevision rows are immutable")
        return 0

    def delete(self):
        raise ImmutableAuthorityError("IntegrationMappingGraphRevision rows are immutable")


class MappingGraphActivationQuerySet(models.QuerySet):
    """Force CRM graph pointer transitions through the guarded service."""

    def bulk_create(self, objs, batch_size=None, ignore_conflicts=False, **kwargs):
        raise ImmutableAuthorityError(
            "IntegrationMappingGraphActivation requires a guarded transition"
        )

    def update(self, **kwargs):
        if kwargs:
            raise ImmutableAuthorityError(
                "IntegrationMappingGraphActivation requires a guarded transition"
            )
        return 0

    def bulk_update(self, objs, fields, batch_size=None):
        if fields:
            raise ImmutableAuthorityError(
                "IntegrationMappingGraphActivation requires a guarded transition"
            )
        return 0

    def delete(self):
        raise ImmutableAuthorityError(
            "IntegrationMappingGraphActivation cannot be deleted directly"
        )


PILOT_VERSION_IMMUTABLE_FIELDS = frozenset(
    {
        "organization",
        "organization_id",
        "mandate",
        "mandate_id",
        "membership_id",
        "version",
        "objective",
        "allowed_actions",
        "risk_ceiling",
        "time_budget_seconds",
        "cost_budget_microunits",
        "effect_budget",
        "expires_at",
        "approval_checkpoints",
        "stop_conditions",
        "authority_hash",
        "supersedes",
        "supersedes_id",
    }
)

APPROVAL_GOVERNED_FIELDS = frozenset(
    {
        "organization",
        "organization_id",
        "principal_kind",
        "principal_subject",
        "action_key",
        "action_version",
        "capability_request",
        "request_hash",
        "proposal_idempotency_key",
        "safe_summary",
        "proposal_run",
        "proposal_run_id",
        "mandate_version",
        "mandate_version_id",
        "proposal_receipt",
        "proposal_receipt_id",
        "expires_at",
        "version",
        "status",
        "resolution_run",
        "resolution_run_id",
        "effect_receipt",
        "effect_receipt_id",
        "decision",
        "decision_idempotency_key",
        "decision_reason",
        "decided_by",
        "decided_by_id",
        "decided_at",
    }
)


class ImmutablePilotVersionQuerySet(models.QuerySet):
    def update(self, **kwargs):
        forbidden = PILOT_VERSION_IMMUTABLE_FIELDS.intersection(kwargs)
        if forbidden:
            raise ImmutableAuthorityError(
                "PilotMandateVersion rows are immutable: " + ", ".join(sorted(forbidden))
            )
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        forbidden = PILOT_VERSION_IMMUTABLE_FIELDS.intersection(fields)
        if forbidden:
            raise ImmutableAuthorityError(
                "PilotMandateVersion rows are immutable: " + ", ".join(sorted(forbidden))
            )
        return super().bulk_update(objs, fields, batch_size=batch_size)


#: Episode fields that are not governed authority but still change only through
#: the guarded instance ``save`` (which refuses them once the row left pending).
APPROVAL_INSTANCE_ONLY_FIELDS = frozenset({"deferred_at"})


class ApprovalEpisodeQuerySet(models.QuerySet):
    def update(self, **kwargs):
        forbidden = (APPROVAL_GOVERNED_FIELDS | APPROVAL_INSTANCE_ONLY_FIELDS).intersection(
            kwargs
        )
        if forbidden:
            raise ImmutableAuthorityError(
                "ApprovalEpisode governed fields require guarded instance transitions: "
                + ", ".join(sorted(forbidden))
            )
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        forbidden = (APPROVAL_GOVERNED_FIELDS | APPROVAL_INSTANCE_ONLY_FIELDS).intersection(
            fields
        )
        if forbidden:
            raise ImmutableAuthorityError(
                "ApprovalEpisode governed fields require guarded instance transitions: "
                + ", ".join(sorted(forbidden))
            )
        return super().bulk_update(objs, fields, batch_size=batch_size)


class ModuleEnablement(TimestampedModel):
    """Organization-scoped module availability and shell configuration."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ENABLED = "enabled", "Enabled"
        DISABLED = "disabled", "Disabled"
        DEPRECATED = "deprecated", "Deprecated"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_module_enablements",
    )
    module_key = models.SlugField(max_length=80, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    contract_key = models.CharField(max_length=160, blank=True, db_index=True)
    route_prefix = models.CharField(max_length=160, blank=True)
    display_order = models.PositiveIntegerField(default=100)
    pinned = models.BooleanField(default=False)
    config = models.JSONField(default=dict, blank=True)
    enabled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="command_center_module_enablements",
    )
    enabled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["display_order", "module_key"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "module_key"],
                name="command_center_module_enablement_org_key_uniq",
            )
        ]
        indexes = [
            models.Index(
                fields=["organization", "status", "display_order"],
                name="command_cen_organiz_b1a1f6_idx",
            ),
            models.Index(
                fields=["organization", "pinned", "status"],
                name="command_cen_organiz_b5f73d_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.module_key} ({self.status})"


class EngineEnablement(TimestampedModel):
    """Organization-scoped engine availability and orchestration configuration."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ENABLED = "enabled", "Enabled"
        PAUSED = "paused", "Paused"
        DISABLED = "disabled", "Disabled"
        DEPRECATED = "deprecated", "Deprecated"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_engine_enablements",
    )
    engine_key = models.SlugField(max_length=80, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    contract_key = models.CharField(max_length=160, blank=True, db_index=True)
    runtime_key = models.SlugField(max_length=120, blank=True)
    primary_module_key = models.SlugField(max_length=80, blank=True)
    pinned = models.BooleanField(default=False)
    config = models.JSONField(default=dict, blank=True)
    enabled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="command_center_engine_enablements",
    )
    enabled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["engine_key"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "engine_key"],
                name="command_center_engine_enablement_org_key_uniq",
            )
        ]
        indexes = [
            models.Index(
                fields=["organization", "status"],
                name="command_cen_organiz_292e69_idx",
            ),
            models.Index(
                fields=["organization", "pinned", "status"],
                name="command_cen_organiz_60445b_idx",
            ),
            models.Index(
                fields=["engine_key", "runtime_key"],
                name="command_cen_engine__f7d2ab_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.engine_key} ({self.status})"


class FeatureFlag(TimestampedModel):
    """Organization-scoped feature flag with optional user-level override."""

    class Status(models.TextChoices):
        ENABLED = "enabled", "Enabled"
        DISABLED = "disabled", "Disabled"
        DRAFT = "draft", "Draft"

    class TargetType(models.TextChoices):
        GLOBAL = "global", "Global"
        MODULE = "module", "Module"
        ENGINE = "engine", "Engine"
        SURFACE = "surface", "Surface"
        AGENT = "agent", "Agent"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_feature_flags",
    )
    flag_key = models.SlugField(max_length=120, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    target_type = models.CharField(
        max_length=20,
        choices=TargetType.choices,
        default=TargetType.GLOBAL,
    )
    target_key = models.SlugField(max_length=120, blank=True, db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="command_center_feature_flags",
    )
    config = models.JSONField(default=dict, blank=True)
    reason = models.TextField(blank=True)
    configured_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="configured_command_center_feature_flags",
    )

    class Meta:
        ordering = ["flag_key", "target_type", "target_key", "user_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "flag_key", "target_type", "target_key"],
                condition=models.Q(user__isnull=True),
                name="command_center_feature_flag_org_default_uniq",
            ),
            models.UniqueConstraint(
                fields=[
                    "organization",
                    "flag_key",
                    "target_type",
                    "target_key",
                    "user",
                ],
                condition=models.Q(user__isnull=False),
                name="command_center_feature_flag_user_override_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "flag_key", "status"],
                name="cc_feat_flag_status_idx",
            ),
            models.Index(
                fields=["organization", "target_type", "target_key"],
                name="cc_feat_flag_target_idx",
            ),
            models.Index(
                fields=["organization", "user", "status"],
                name="cc_feat_flag_user_idx",
            ),
        ]

    def __str__(self) -> str:
        scope = self.user_id or "organization"
        target = self.target_key or self.target_type
        return f"{self.flag_key}:{target} ({scope})"


class EngineRun(TimestampedModel):
    """A durable run record for one Command Center engine outcome."""

    class Status(models.TextChoices):
        CREATED = "created", "Created"
        RUNNING = "running", "Running"
        PENDING_APPROVAL = "pending_approval", "Pending Approval"
        BLOCKED = "blocked", "Blocked"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    class EpisodeKind(models.TextChoices):
        STANDARD = "standard", "Standard"
        PROPOSAL = "proposal", "Approval Proposal"
        RESOLUTION = "resolution", "Approval Resolution"
        PILOT = "pilot", "Pilot"

    class SafetyMode(models.TextChoices):
        READ_ONLY = "read_only", "Read Only"
        DRY_RUN = "dry_run", "Dry Run"
        CONTRACT_GATED = "contract_gated", "Contract Gated"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_engine_runs",
    )
    engine_key = models.SlugField(max_length=80, db_index=True)
    runtime_key = models.SlugField(max_length=120, db_index=True)
    admission_key = models.CharField(
        max_length=255,
        blank=True,
        default="",
        db_default="",
        db_index=True,
    )
    request_hash = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_default="",
        db_index=True,
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.CREATED)
    safety_mode = models.CharField(
        max_length=20,
        choices=SafetyMode.choices,
        default=SafetyMode.DRY_RUN,
        db_index=True,
    )
    initiated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="command_center_engine_runs",
    )
    context_profile_id = models.CharField(max_length=120, blank=True, db_index=True)
    source_contract_key = models.CharField(max_length=120, blank=True)
    subject_id = models.CharField(max_length=160, blank=True, db_index=True)
    current_step_key = models.CharField(max_length=120, blank=True)
    blocked_reason = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    value_attribution = models.JSONField(default=dict, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    #: Bounded lifetime for a RUNNING run, mirroring the TaskOutbox lease shape
    #: (``task_outbox.models.TaskOutbox.lease_expires_at``). Stamped when the run
    #: is created and renewed on ``runtime_service`` engine-step transitions. The
    #: capability door writes its ``EngineRunStep`` rows directly and never routes
    #: through ``runtime_service``, so it does NOT renew: a run driven entirely
    #: through the door keeps only the lease stamped at creation. See
    #: ``engine_run_lease`` for what that does and does not protect.
    #: A RUNNING row whose lease has lapsed
    #: no longer counts toward ``CapacityBudget.max_concurrent_runs``, so an
    #: abandoned run cannot throttle an organization forever.
    #:
    #: NULL means "never leased": rows written before this field existed, and any
    #: creation path that bypasses ``create_engine_run``. Those are age-bounded on
    #: ``created_at`` instead, which is always populated -- ``started_at`` is not,
    #: because the RUNNING transitions in ``runtime_service`` save only
    #: ``current_step_key``/``status``/``updated_at``.
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    root_episode_id = models.UUIDField(null=True, blank=True, db_index=True)
    parent_run = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="resolution_runs",
    )
    episode_kind = models.CharField(
        max_length=20,
        choices=EpisodeKind.choices,
        default=EpisodeKind.STANDARD,
        db_index=True,
    )
    terminal_reason = models.SlugField(max_length=120, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "engine_key", "admission_key"],
                condition=~models.Q(admission_key=""),
                name="cc_engine_run_admission_uniq",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(admission_key="", request_hash="")
                    | (~models.Q(admission_key="") & ~models.Q(request_hash=""))
                ),
                name="cc_engine_run_admission_hash_pair",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "engine_key", "status"],
                name="command_cen_organiz_417f9b_idx",
            ),
            models.Index(
                fields=["organization", "runtime_key", "status"],
                name="command_cen_organiz_d3bd13_idx",
            ),
            models.Index(
                fields=["organization", "created_at"],
                name="command_cen_organiz_94566c_idx",
            ),
            models.Index(
                fields=["engine_key", "status"],
                name="command_cen_engine__04b991_idx",
            ),
            # No index on lease_expires_at, deliberately. An earlier revision added
            # (status, lease_expires_at) and claimed it served both readers; it
            # serves neither. The capacity count filters
            # organization + engine_key + status, already covered above. The reaper
            # leads with organization_id, which that index does not contain at all,
            # and status alone is too low-cardinality to help.
            #
            # The cost was real even though the benefit was not: indexing
            # lease_expires_at makes every lease renewal a non-HOT update, and
            # renewal now happens on every runtime_service step transition -- the
            # engine's hottest write path. Paying continuous write amplification
            # there to speed a bounded periodic sweep is the wrong trade. RUNNING
            # rows are bounded by CapacityBudget.max_concurrent_runs, so the
            # reaper's per-organization scan stays small without an index.
        ]

    def __str__(self) -> str:
        return f"{self.engine_key} run {self.id} ({self.status})"


class EngineRunStep(TimestampedModel):
    """A durable step record inside an engine run."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        BLOCKED = "blocked", "Blocked"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Skipped"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_engine_run_steps",
    )
    run = models.ForeignKey(EngineRun, on_delete=models.CASCADE, related_name="steps")
    step_key = models.SlugField(max_length=120)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    module_key = models.SlugField(max_length=80, blank=True)
    capability_key = models.SlugField(max_length=120, blank=True)
    request_hash = models.CharField(max_length=64, blank=True, default="", db_index=True)
    agent_run_id = models.CharField(max_length=160, blank=True, db_index=True)
    langfuse_trace_id = models.CharField(max_length=160, blank=True, db_index=True)
    policy_decision_id = models.CharField(max_length=160, blank=True, db_index=True)
    blocked_reason = models.TextField(blank=True)
    input_summary = models.JSONField(default=dict, blank=True)
    output_summary = models.JSONField(default=dict, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["run", "step_key"],
                name="command_center_engine_step_run_key_uniq",
            )
        ]
        indexes = [
            models.Index(
                fields=["organization", "status"],
                name="command_cen_organiz_538bea_idx",
            ),
            models.Index(
                fields=["run", "status"],
                name="command_cen_run_id_207f09_idx",
            ),
            models.Index(
                fields=["module_key", "capability_key"],
                name="command_cen_module__a17ad8_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.run.engine_key}.{self.step_key} ({self.status})"


class CapabilityInvocationReceipt(TimestampedModel):
    """Redacted L1 receipt and idempotency record for the capability door."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PENDING_APPROVAL = "pending_approval", "Pending Approval"
        SUCCEEDED = "succeeded", "Succeeded"
        DENIED = "denied", "Denied"
        FAILED = "failed", "Failed"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="capability_invocation_receipts",
    )
    receipt_id = models.UUIDField(default=uuid4, unique=True, editable=False)
    action_key = models.CharField(max_length=255, db_index=True)
    action_version = models.PositiveIntegerField()
    request_hash = models.CharField(max_length=64, db_index=True)
    idempotency_key = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    principal_kind = models.CharField(max_length=20)
    principal_subject = models.CharField(max_length=255)
    effect = models.CharField(max_length=32)
    mode = models.CharField(max_length=20)
    run = models.ForeignKey(
        EngineRun,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="capability_receipts",
    )
    step_key = models.CharField(max_length=120, blank=True, default="")
    receipt_payload = models.JSONField(default=dict, blank=True)
    invocation_claim_token = models.UUIDField(null=True, blank=True)
    invocation_lease_expires_at = models.DateTimeField(null=True, blank=True)
    policy_decision = models.ForeignKey(
        "command_center.PolicyDecision",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="capability_receipts",
    )
    approval_episode = models.ForeignKey(
        "command_center.ApprovalEpisode",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="capability_receipts",
    )
    mandate_version = models.ForeignKey(
        "command_center.PilotMandateVersion",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="capability_receipts",
    )

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "organization",
                    "action_key",
                    "action_version",
                    "idempotency_key",
                ],
                condition=~models.Q(idempotency_key=""),
                name="cc_cap_receipt_idempotency_uniq",
            )
        ]
        indexes = [
            models.Index(
                fields=["organization", "action_key", "status"],
                name="cc_cap_receipt_action_idx",
            ),
            models.Index(
                fields=["organization", "run", "step_key"],
                name="cc_cap_receipt_run_step_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.action_key} v{self.action_version} ({self.status})"


class PilotMandate(TimestampedModel):
    """Durable root for a bounded pilot authority grant."""

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        STOPPED = "stopped", "Stopped"
        REVOKED = "revoked", "Revoked"
        COMPLETED = "completed", "Completed"
        EXPIRED = "expired", "Expired"
        BUDGET_EXHAUSTED = "budget_exhausted", "Budget Exhausted"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="pilot_mandates",
    )
    principal_kind = models.CharField(max_length=20, default="user")
    principal_subject = models.CharField(max_length=255, db_index=True)
    membership_id = models.UUIDField(db_index=True)
    status = models.CharField(
        max_length=24,
        choices=Status.choices,
        default=Status.ACTIVE,
        db_index=True,
    )
    current_version = models.PositiveIntegerField(default=1)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_pilot_mandates",
    )
    stopped_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    terminal_reason = models.SlugField(max_length=120, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["organization", "principal_subject", "status"],
                name="cc_pilot_principal_status_idx",
            ),
            models.Index(
                fields=["organization", "status", "created_at"],
                name="cc_pilot_org_status_idx",
            ),
        ]


class PilotMandateVersion(TimestampedModel):
    """Immutable authority envelope. Usage is recorded in separate ledger rows."""

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="pilot_mandate_versions",
    )
    mandate = models.ForeignKey(
        PilotMandate,
        on_delete=models.CASCADE,
        related_name="versions",
    )
    membership_id = models.UUIDField(db_index=True)
    version = models.PositiveIntegerField()
    objective = models.TextField()
    allowed_actions = models.JSONField(default=list)
    risk_ceiling = models.PositiveSmallIntegerField(default=0)
    time_budget_seconds = models.PositiveIntegerField(default=0)
    cost_budget_microunits = models.PositiveBigIntegerField(default=0)
    effect_budget = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField()
    approval_checkpoints = models.JSONField(default=list, blank=True)
    stop_conditions = models.JSONField(default=list, blank=True)
    authority_hash = models.CharField(max_length=64, db_index=True)
    supersedes = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="superseded_by",
    )
    objects = ImmutablePilotVersionQuerySet.as_manager()

    class Meta:
        ordering = ["mandate_id", "-version"]
        constraints = [
            models.UniqueConstraint(
                fields=["mandate", "version"],
                name="cc_pilot_mandate_version_uniq",
            ),
            models.UniqueConstraint(
                fields=["organization", "authority_hash"],
                name="cc_pilot_authority_hash_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "mandate", "version"],
                name="cc_pilot_version_lookup_idx",
            )
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ImmutableAuthorityError("PilotMandateVersion rows are immutable")
        return super().save(*args, **kwargs)


class PilotMandateBudgetReservation(TimestampedModel):
    """Atomic, idempotent budget reservation and receipt lineage."""

    class Status(models.TextChoices):
        RESERVED = "reserved", "Reserved"
        COMMITTED = "committed", "Committed"
        RELEASED = "released", "Released"
        DENIED = "denied", "Denied"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="pilot_budget_reservations",
    )
    mandate_version = models.ForeignKey(
        PilotMandateVersion,
        on_delete=models.CASCADE,
        related_name="budget_reservations",
    )
    idempotency_key = models.CharField(max_length=255)
    action_key = models.CharField(max_length=255)
    action_version = models.PositiveIntegerField()
    request_hash = models.CharField(max_length=64)
    time_units = models.PositiveIntegerField(default=0)
    cost_units = models.PositiveBigIntegerField(default=0)
    effect_units = models.PositiveIntegerField(default=0)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.RESERVED,
        db_index=True,
    )
    capability_receipt = models.ForeignKey(
        CapabilityInvocationReceipt,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="pilot_budget_reservations",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["mandate_version", "idempotency_key"],
                name="cc_pilot_budget_idempotency_uniq",
            )
        ]
        indexes = [
            models.Index(
                fields=["organization", "mandate_version", "status"],
                name="cc_pilot_budget_status_idx",
            )
        ]


class ApprovalEpisode(TimestampedModel):
    """D20 proposal/decision record; the proposal run is never resumed."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        EXECUTING = "executing", "Executing"
        COMPLETED = "completed", "Completed"
        DENIED = "denied", "Denied"
        FAILED = "failed", "Failed"
        EXPIRED = "expired", "Expired"
        # A newer proposal on the same supersede slot replaced this pending one.
        SUPERSEDED = "superseded", "Superseded"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="approval_episodes",
    )
    version = models.PositiveIntegerField(default=1)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    principal_kind = models.CharField(max_length=20)
    principal_subject = models.CharField(max_length=255, db_index=True)
    action_key = models.CharField(max_length=255, db_index=True)
    action_version = models.PositiveIntegerField()
    capability_request = models.JSONField(default=dict)
    request_hash = models.CharField(max_length=64, db_index=True)
    proposal_idempotency_key = models.CharField(max_length=255)
    safe_summary = models.JSONField(default=dict, blank=True)
    proposal_run = models.OneToOneField(
        EngineRun,
        on_delete=models.CASCADE,
        related_name="approval_proposal",
    )
    resolution_run = models.OneToOneField(
        EngineRun,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="approval_resolution",
    )
    mandate_version = models.ForeignKey(
        PilotMandateVersion,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="approval_episodes",
    )
    proposal_receipt = models.OneToOneField(
        CapabilityInvocationReceipt,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="proposed_approval_episode",
    )
    effect_receipt = models.OneToOneField(
        CapabilityInvocationReceipt,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="resolved_approval_episode",
    )
    decision = models.CharField(max_length=20, blank=True)
    decision_idempotency_key = models.CharField(max_length=255, blank=True)
    decision_reason = models.TextField(blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="resolved_approval_episodes",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    # "Not now": the proposing user set this review aside. Non-governed (no
    # version bump, no decision); settable only while the episode is pending.
    deferred_at = models.DateTimeField(null=True, blank=True)
    objects = ApprovalEpisodeQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "proposal_idempotency_key"],
                name="cc_approval_proposal_idem_uniq",
            ),
            models.UniqueConstraint(
                fields=["organization", "decision_idempotency_key"],
                condition=~models.Q(decision_idempotency_key=""),
                name="cc_approval_decision_idem_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "status", "created_at"],
                name="cc_approval_episode_status_idx",
            )
        ]

    def save(self, *args, **kwargs):
        if self._state.adding:
            return super().save(*args, **kwargs)
        original = (
            type(self)
            ._base_manager.filter(pk=self.pk)
            .values(
                *[
                    field
                    for field in APPROVAL_GOVERNED_FIELDS
                    if not field.endswith("_id")
                    and field
                    not in {
                        "organization",
                        "proposal_run",
                        "mandate_version",
                        "proposal_receipt",
                        "resolution_run",
                        "effect_receipt",
                        "decided_by",
                    }
                ],
                "organization_id",
                "proposal_run_id",
                "mandate_version_id",
                "proposal_receipt_id",
                "resolution_run_id",
                "effect_receipt_id",
                "decided_by_id",
                "deferred_at",
            )
            .get()
        )
        if (
            original["deferred_at"] != self.deferred_at
            and original["status"] != self.Status.PENDING
        ):
            raise ImmutableAuthorityError(
                "ApprovalEpisode deferral is only settable while pending"
            )
        immutable = {
            "organization_id",
            "principal_kind",
            "principal_subject",
            "action_key",
            "action_version",
            "capability_request",
            "request_hash",
            "proposal_idempotency_key",
            "safe_summary",
            "proposal_run_id",
            "mandate_version_id",
            "proposal_receipt_id",
            "expires_at",
        }
        changed_immutable = [
            field for field in immutable if original[field] != getattr(self, field)
        ]
        if changed_immutable:
            raise ImmutableAuthorityError(
                "ApprovalEpisode proposal fields are immutable: "
                + ", ".join(sorted(changed_immutable))
            )
        if original["decision"]:
            decision_fields = {
                "decision",
                "decision_idempotency_key",
                "decision_reason",
                "decided_by_id",
                "decided_at",
            }
            if any(original[field] != getattr(self, field) for field in decision_fields):
                raise ImmutableAuthorityError("ApprovalEpisode decision is immutable")
        allowed_status = {
            self.Status.PENDING: {
                self.Status.PENDING,
                self.Status.APPROVED,
                self.Status.REJECTED,
                self.Status.EXPIRED,
                self.Status.SUPERSEDED,
            },
            self.Status.APPROVED: {self.Status.APPROVED, self.Status.EXECUTING},
            self.Status.EXECUTING: {
                self.Status.EXECUTING,
                self.Status.COMPLETED,
                self.Status.FAILED,
                self.Status.DENIED,
            },
        }
        if original["status"] != self.status and self.status not in allowed_status.get(
            original["status"], {original["status"]}
        ):
            raise ImmutableAuthorityError(
                f"invalid ApprovalEpisode transition {original['status']} -> {self.status}"
            )
        if (
            original["resolution_run_id"] is not None
            and original["resolution_run_id"] != self.resolution_run_id
        ):
            raise ImmutableAuthorityError("ApprovalEpisode resolution run is immutable")
        if (
            original["effect_receipt_id"] is not None
            and original["effect_receipt_id"] != self.effect_receipt_id
        ):
            raise ImmutableAuthorityError("ApprovalEpisode effect receipt is immutable")
        return super().save(*args, **kwargs)


class ApprovalPreference(TimestampedModel):
    """A remembered Always approve grant, scoped to one organization, user, and action.

    D20 reviews are per episode. This row is the explicit standing grant a user
    records with the Always approve decision, and it is deliberately narrow: the
    gate honors it only for the exact organization, principal, and action key
    that recorded it. It carries no episode authority of its own.
    """

    class Decision(models.TextChoices):
        ALWAYS_APPROVE = "always_approve", "Always approve"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_approval_preferences",
    )
    principal_subject = models.CharField(max_length=255, db_index=True)
    action_key = models.CharField(max_length=255, db_index=True)
    decision = models.CharField(
        max_length=20,
        choices=Decision.choices,
        default=Decision.ALWAYS_APPROVE,
    )

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "principal_subject", "action_key"],
                name="cc_approval_preference_scope_uniq",
            )
        ]


class EngineEvent(TimestampedModel):
    """Append-only audit event emitted by an engine run or run step."""

    class Severity(models.TextChoices):
        INFO = "info", "Info"
        WARNING = "warning", "Warning"
        ERROR = "error", "Error"
        BLOCKER = "blocker", "Blocker"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_engine_events",
    )
    run = models.ForeignKey(EngineRun, on_delete=models.CASCADE, related_name="events")
    step = models.ForeignKey(
        EngineRunStep,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="events",
    )
    event_type = models.SlugField(max_length=120, db_index=True)
    severity = models.CharField(max_length=20, choices=Severity.choices, default=Severity.INFO)
    message = models.TextField(blank=True)
    agent_trace_id = models.CharField(max_length=160, blank=True, db_index=True)
    policy_decision_id = models.CharField(max_length=160, blank=True, db_index=True)
    data_movement_event_id = models.CharField(max_length=160, blank=True, db_index=True)
    approval_decision_id = models.CharField(max_length=160, blank=True, db_index=True)
    integration_readback_id = models.CharField(max_length=160, blank=True, db_index=True)
    payload = models.JSONField(default=dict, blank=True)
    value_delta = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(
                fields=["organization", "event_type"],
                name="command_cen_organiz_5fe1ef_idx",
            ),
            models.Index(
                fields=["run", "event_type"],
                name="command_cen_run_id_a34a2e_idx",
            ),
            models.Index(
                fields=["severity", "created_at"],
                name="command_cen_severit_f5ea4d_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.event_type} for {self.run.engine_key}"


class PolicyConfiguration(TimestampedModel):
    """Org and engine scoped policy/configuration selected before decisions run."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        DISABLED = "disabled", "Disabled"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_policy_configurations",
    )
    engine_key = models.SlugField(max_length=80, db_index=True)
    policy_key = models.SlugField(max_length=120, db_index=True)
    policy_category = models.SlugField(max_length=80, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    mode = models.CharField(max_length=80, blank=True)
    config = models.JSONField(default=dict, blank=True)
    required_contracts = models.JSONField(default=list, blank=True)
    version = models.PositiveIntegerField(default=1)
    effective_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    configured_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="command_center_policy_configurations",
    )

    class Meta:
        ordering = ["engine_key", "policy_category", "policy_key", "-version"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "engine_key", "policy_key", "version"],
                name="command_center_policy_config_version_uniq",
            )
        ]
        indexes = [
            models.Index(
                fields=["organization", "engine_key", "status"],
                name="command_cen_organiz_2dbbe3_idx",
            ),
            models.Index(
                fields=["organization", "policy_category", "status"],
                name="command_cen_organiz_78a4e6_idx",
            ),
            models.Index(
                fields=["engine_key", "policy_key", "status"],
                name="command_cen_engine__f704af_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.engine_key}.{self.policy_key} v{self.version}"


class CapacityBudget(TimestampedModel):
    """Capacity throttle configuration above lanes, sequences, and engines."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        DISABLED = "disabled", "Disabled"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_capacity_budgets",
    )
    engine_key = models.SlugField(max_length=80, db_index=True)
    budget_key = models.SlugField(max_length=120, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    scope = models.CharField(max_length=80, default="organization_engine")
    max_concurrent_runs = models.PositiveIntegerField(default=1)
    max_ready_records_per_run = models.PositiveIntegerField(default=0)
    max_crm_writes_per_run = models.PositiveIntegerField(default=0)
    max_sends_per_day = models.PositiveIntegerField(default=0)
    max_rep_tasks_per_day = models.PositiveIntegerField(default=0)
    config = models.JSONField(default=dict, blank=True)
    version = models.PositiveIntegerField(default=1)
    effective_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    configured_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="command_center_capacity_budgets",
    )

    class Meta:
        ordering = ["engine_key", "budget_key", "-version"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "engine_key", "budget_key", "version"],
                name="command_center_capacity_budget_version_uniq",
            )
        ]
        indexes = [
            models.Index(
                fields=["organization", "engine_key", "status"],
                name="command_cen_organiz_a57386_idx",
            ),
            models.Index(
                fields=["engine_key", "budget_key", "status"],
                name="command_cen_engine__c8b565_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.engine_key}.{self.budget_key} v{self.version}"


class IntegrationFieldMapping(TimestampedModel):
    """Tenant-scoped expected field contract for one engine/provider/object path."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        NEEDS_REVIEW = "needs_review", "Needs Review"
        DISABLED = "disabled", "Disabled"

    class Direction(models.TextChoices):
        INBOUND = "inbound", "Inbound"
        OUTBOUND = "outbound", "Outbound"
        BIDIRECTIONAL = "bidirectional", "Bidirectional"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_integration_field_mappings",
    )
    engine_key = models.SlugField(max_length=80, db_index=True)
    provider_key = models.SlugField(max_length=80, db_index=True)
    object_type = models.SlugField(max_length=80, db_index=True)
    mapping_key = models.SlugField(max_length=160, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    direction = models.CharField(
        max_length=20,
        choices=Direction.choices,
        default=Direction.OUTBOUND,
        db_index=True,
    )
    source_field = models.CharField(max_length=160, blank=True)
    canonical_field = models.CharField(max_length=160, db_index=True)
    provider_field = models.CharField(max_length=160, db_index=True)
    required = models.BooleanField(default=True, db_index=True)
    transform = models.JSONField(default=dict, blank=True)
    validation = models.JSONField(default=dict, blank=True)
    notes = models.TextField(blank=True)
    version = models.PositiveIntegerField(default=1)
    configured_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="command_center_integration_field_mappings",
    )
    objects = ReferencedIntegrationFieldMappingQuerySet.as_manager()
    all_objects = ReferencedIntegrationFieldMappingQuerySet.as_manager()

    class Meta:
        ordering = ["engine_key", "provider_key", "object_type", "mapping_key", "-version"]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "organization",
                    "engine_key",
                    "provider_key",
                    "object_type",
                    "mapping_key",
                    "version",
                ],
                name="command_center_field_mapping_version_uniq",
            )
        ]
        indexes = [
            models.Index(
                fields=["organization", "engine_key", "provider_key", "status"],
                name="command_cen_organiz_1fd842_idx",
            ),
            models.Index(
                fields=["provider_key", "object_type", "status"],
                name="cmd_cen_prov_obj_stat_idx",
            ),
            models.Index(
                fields=["engine_key", "canonical_field"],
                name="command_cen_engine__c5cf31_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.engine_key}.{self.provider_key}.{self.mapping_key} v{self.version}"

    def save(self, *args, **kwargs):
        if self._state.adding:
            return super().save(*args, **kwargs)
        if self.mapping_bundle_memberships.exists():
            original = (
                type(self)
                ._base_manager.filter(pk=self.pk)
                .values(
                    "organization_id",
                    "engine_key",
                    "provider_key",
                    "object_type",
                    "mapping_key",
                    "direction",
                    "source_field",
                    "canonical_field",
                    "provider_field",
                    "required",
                    "transform",
                    "validation",
                    "version",
                )
                .get()
            )
            changed = [field for field in original if original[field] != getattr(self, field)]
            if changed:
                raise ImmutableAuthorityError(
                    "Referenced IntegrationFieldMapping row-version fields are immutable: "
                    + ", ".join(sorted(changed))
                )
        return super().save(*args, **kwargs)


class IntegrationMappingBundleRevision(TimestampedModel):
    """Immutable ordered CRM mapping configuration for one tenant scope."""

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="integration_mapping_bundle_revisions",
    )
    provider_key = models.SlugField(max_length=80, db_index=True)
    use_case_key = models.SlugField(max_length=80, db_index=True)
    target_object = models.SlugField(max_length=80, db_index=True)
    revision = models.PositiveIntegerField()
    target_config = models.JSONField(default=dict)
    required_fields = models.JSONField(default=list)
    content_hash = models.CharField(max_length=64, db_index=True)
    supersedes = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="superseding_revisions",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_integration_mapping_bundle_revisions",
    )
    objects = ImmutableMappingBundleQuerySet.as_manager()
    all_objects = ImmutableMappingBundleQuerySet.as_manager()

    class Meta:
        ordering = ["provider_key", "use_case_key", "target_object", "-revision"]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "organization",
                    "provider_key",
                    "use_case_key",
                    "target_object",
                    "revision",
                ],
                name="cc_map_bundle_scope_revision_uniq",
            ),
            models.UniqueConstraint(
                fields=[
                    "organization",
                    "provider_key",
                    "use_case_key",
                    "target_object",
                    "content_hash",
                ],
                name="cc_map_bundle_scope_hash_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "provider_key", "use_case_key", "target_object"],
                name="cc_map_bundle_scope_idx",
            ),
            models.Index(
                fields=["organization", "content_hash"],
                name="cc_map_bundle_hash_idx",
            ),
        ]

    def save(self, *args, **kwargs):
        if self._state.adding and not getattr(self, "_allow_mapping_bundle_creation", False):
            raise ImmutableAuthorityError(
                "IntegrationMappingBundleRevision requires the guarded compiler"
            )
        if not self._state.adding:
            raise ImmutableAuthorityError("IntegrationMappingBundleRevision rows are immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableAuthorityError("IntegrationMappingBundleRevision rows are immutable")

    def __str__(self) -> str:
        return f"{self.provider_key}.{self.use_case_key}.{self.target_object} " f"r{self.revision}"


class IntegrationMappingBundleMembership(TimestampedModel):
    """Immutable canonical snapshot of one mapping row in a bundle revision."""

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="integration_mapping_bundle_memberships",
    )
    bundle = models.ForeignKey(
        IntegrationMappingBundleRevision,
        on_delete=models.PROTECT,
        related_name="memberships",
    )
    mapping = models.ForeignKey(
        IntegrationFieldMapping,
        on_delete=models.PROTECT,
        related_name="mapping_bundle_memberships",
    )
    ordinal = models.PositiveIntegerField()
    mapping_version = models.PositiveIntegerField()
    row_hash = models.CharField(max_length=64)
    snapshot = models.JSONField()
    objects = ImmutableMappingBundleQuerySet.as_manager()
    all_objects = ImmutableMappingBundleQuerySet.as_manager()

    class Meta:
        ordering = ["bundle_id", "ordinal"]
        constraints = [
            models.UniqueConstraint(
                fields=["bundle", "ordinal"],
                name="cc_map_bundle_member_ordinal_uniq",
            ),
            models.UniqueConstraint(
                fields=["bundle", "mapping"],
                name="cc_map_bundle_member_mapping_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "bundle", "ordinal"],
                name="cc_map_bundle_member_idx",
            ),
            models.Index(
                fields=["mapping", "mapping_version"],
                name="cc_map_bundle_mapping_idx",
            ),
        ]

    def save(self, *args, **kwargs):
        if self._state.adding and not getattr(self, "_allow_mapping_bundle_creation", False):
            raise ImmutableAuthorityError(
                "IntegrationMappingBundleMembership requires the guarded compiler"
            )
        if not self._state.adding:
            raise ImmutableAuthorityError("IntegrationMappingBundleMembership rows are immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableAuthorityError("IntegrationMappingBundleMembership rows are immutable")


class IntegrationMappingBundleActivation(TimestampedModel):
    """Single guarded active bundle pointer for one tenant mapping scope."""

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="integration_mapping_bundle_activations",
    )
    provider_key = models.SlugField(max_length=80, db_index=True)
    use_case_key = models.SlugField(max_length=80, db_index=True)
    target_object = models.SlugField(max_length=80, db_index=True)
    bundle = models.ForeignKey(
        IntegrationMappingBundleRevision,
        on_delete=models.PROTECT,
        related_name="active_pointers",
    )
    bundle_hash = models.CharField(max_length=64)
    previous_bundle = models.ForeignKey(
        IntegrationMappingBundleRevision,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="replacement_activations",
    )
    activation_sequence = models.PositiveIntegerField(default=1)
    activated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="activated_integration_mapping_bundles",
    )
    activated_at = models.DateTimeField()
    objects = MappingBundleActivationQuerySet.as_manager()
    all_objects = MappingBundleActivationQuerySet.as_manager()

    class Meta:
        ordering = ["provider_key", "use_case_key", "target_object"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "provider_key", "use_case_key", "target_object"],
                name="cc_map_bundle_active_scope_uniq",
            )
        ]
        indexes = [
            models.Index(
                fields=["organization", "provider_key", "use_case_key", "target_object"],
                name="cc_map_bundle_active_idx",
            )
        ]

    def _validate_bundle_scope(self) -> None:
        bundle = self.bundle
        expected_scope = (
            self.organization_id,
            self.provider_key,
            self.use_case_key,
            self.target_object,
        )
        actual_scope = (
            bundle.organization_id,
            bundle.provider_key,
            bundle.use_case_key,
            bundle.target_object,
        )
        if expected_scope != actual_scope or self.bundle_hash != bundle.content_hash:
            raise ImmutableAuthorityError(
                "IntegrationMappingBundleActivation bundle scope or hash does not match"
            )
        if self.previous_bundle_id:
            previous = self.previous_bundle
            previous_scope = (
                previous.organization_id,
                previous.provider_key,
                previous.use_case_key,
                previous.target_object,
            )
            if previous_scope != expected_scope:
                raise ImmutableAuthorityError(
                    "IntegrationMappingBundleActivation previous bundle scope does not match"
                )

    def save(self, *args, **kwargs):
        self._validate_bundle_scope()
        if not getattr(self, "_allow_mapping_bundle_transition", False):
            raise ImmutableAuthorityError(
                "IntegrationMappingBundleActivation requires a guarded transition"
            )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableAuthorityError(
            "IntegrationMappingBundleActivation cannot be deleted directly"
        )


class IntegrationMappingGraphRevision(TimestampedModel):
    """Immutable ordered graph selecting exact CRM mapping bundle revisions."""

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="integration_mapping_graph_revisions",
    )
    provider_key = models.SlugField(max_length=80, db_index=True)
    use_case_key = models.SlugField(max_length=80, db_index=True)
    revision = models.PositiveIntegerField()
    nodes = models.JSONField(default=list)
    content_hash = models.CharField(max_length=64, db_index=True)
    supersedes = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="superseding_graph_revisions",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_integration_mapping_graph_revisions",
    )
    objects = ImmutableMappingGraphQuerySet.as_manager()
    all_objects = ImmutableMappingGraphQuerySet.as_manager()

    class Meta:
        ordering = ["provider_key", "use_case_key", "-revision"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "provider_key", "use_case_key", "revision"],
                name="cc_map_graph_scope_rev_uniq",
            ),
            models.UniqueConstraint(
                fields=["organization", "provider_key", "use_case_key", "content_hash"],
                name="cc_map_graph_scope_hash_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "provider_key", "use_case_key"],
                name="cc_map_graph_scope_idx",
            ),
            models.Index(
                fields=["organization", "content_hash"],
                name="cc_map_graph_hash_idx",
            ),
        ]

    def save(self, *args, **kwargs):
        if self._state.adding and not getattr(self, "_allow_mapping_graph_creation", False):
            raise ImmutableAuthorityError(
                "IntegrationMappingGraphRevision requires the guarded compiler"
            )
        if not self._state.adding:
            raise ImmutableAuthorityError("IntegrationMappingGraphRevision rows are immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableAuthorityError("IntegrationMappingGraphRevision rows are immutable")

    def __str__(self) -> str:
        return f"{self.provider_key}.{self.use_case_key} graph r{self.revision}"


class IntegrationMappingGraphActivation(TimestampedModel):
    """Single guarded active graph pointer for one organization mapping scope."""

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="integration_mapping_graph_activations",
    )
    provider_key = models.SlugField(max_length=80, db_index=True)
    use_case_key = models.SlugField(max_length=80, db_index=True)
    graph = models.ForeignKey(
        IntegrationMappingGraphRevision,
        on_delete=models.PROTECT,
        related_name="active_pointers",
    )
    graph_hash = models.CharField(max_length=64)
    previous_graph = models.ForeignKey(
        IntegrationMappingGraphRevision,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="replacement_activations",
    )
    activation_sequence = models.PositiveIntegerField(default=1)
    activated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="activated_integration_mapping_graphs",
    )
    activated_at = models.DateTimeField()
    objects = MappingGraphActivationQuerySet.as_manager()
    all_objects = MappingGraphActivationQuerySet.as_manager()

    class Meta:
        ordering = ["provider_key", "use_case_key"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "provider_key", "use_case_key"],
                name="cc_map_graph_active_scope_uniq",
            )
        ]
        indexes = [
            models.Index(
                fields=["organization", "provider_key", "use_case_key"],
                name="cc_map_graph_active_idx",
            )
        ]

    def _validate_graph_scope(self) -> None:
        expected_scope = (self.organization_id, self.provider_key, self.use_case_key)
        actual_scope = (
            self.graph.organization_id,
            self.graph.provider_key,
            self.graph.use_case_key,
        )
        if expected_scope != actual_scope or self.graph_hash != self.graph.content_hash:
            raise ImmutableAuthorityError(
                "IntegrationMappingGraphActivation graph scope or hash does not match"
            )
        if self.previous_graph_id:
            previous_scope = (
                self.previous_graph.organization_id,
                self.previous_graph.provider_key,
                self.previous_graph.use_case_key,
            )
            if previous_scope != expected_scope:
                raise ImmutableAuthorityError(
                    "IntegrationMappingGraphActivation previous graph scope does not match"
                )

    def save(self, *args, **kwargs):
        self._validate_graph_scope()
        if not getattr(self, "_allow_mapping_graph_transition", False):
            raise ImmutableAuthorityError(
                "IntegrationMappingGraphActivation requires a guarded transition"
            )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableAuthorityError(
            "IntegrationMappingGraphActivation cannot be deleted directly"
        )


class ConfigurationAuditEvent(TimestampedModel):
    """Append-only evidence for operator and agent configuration changes."""

    class ResourceType(models.TextChoices):
        FEATURE_FLAG = "feature_flag", "Feature Flag"
        POLICY_CONFIGURATION = "policy_configuration", "Policy Configuration"
        CAPACITY_BUDGET = "capacity_budget", "Capacity Budget"
        INTEGRATION_FIELD_MAPPING = "integration_field_mapping", "Integration Field Mapping"
        INTEGRATION_PROVIDER_SETTING = (
            "integration_provider_setting",
            "Integration Provider Setting",
        )
        CAPABILITY_ACCESS = "capability_access", "Capability Access"
        MODULE_ENABLEMENT = "module_enablement", "Module Enablement"
        ENGINE_ENABLEMENT = "engine_enablement", "Engine Enablement"

    class Action(models.TextChoices):
        CREATED = "created", "Created"
        UPDATED = "updated", "Updated"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_configuration_audit_events",
    )
    resource_type = models.CharField(max_length=80, choices=ResourceType.choices, db_index=True)
    resource_id = models.CharField(max_length=80, db_index=True)
    action = models.CharField(max_length=40, choices=Action.choices, db_index=True)
    surface_key = models.SlugField(max_length=80, default="command_center_api", db_index=True)
    action_key = models.CharField(max_length=200, blank=True, db_index=True)
    engine_key = models.SlugField(max_length=80, blank=True, db_index=True)
    module_key = models.SlugField(max_length=80, blank=True, db_index=True)
    provider_key = models.SlugField(max_length=80, blank=True, db_index=True)
    target_key = models.CharField(max_length=200, blank=True, db_index=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="command_center_configuration_audit_events",
    )
    request_path = models.CharField(max_length=240, blank=True)
    payload_preview = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["organization", "resource_type", "created_at"],
                name="cc_config_audit_resource_idx",
            ),
            models.Index(
                fields=["organization", "engine_key", "created_at"],
                name="cc_config_audit_engine_idx",
            ),
            models.Index(
                fields=["organization", "surface_key", "created_at"],
                name="cc_config_audit_surface_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.resource_type}.{self.action} ({self.surface_key})"


class PolicyDecision(TimestampedModel):
    """A durable policy/configuration decision made for an engine run."""

    class Decision(models.TextChoices):
        ALLOW = "allow", "Allow"
        BLOCK = "block", "Block"
        REVIEW = "review", "Needs Review"
        TRANSFORM = "transform", "Transform"
        # NO MEMBER HERE MEANS "RELEASED", AND THAT IS A DECISION RATHER THAN AN OMISSION.
        #
        # ``capacity_usage_today`` (``command_center/control_plane_read_model.py``) turns
        # these rows into a daily usage number ADDITIVELY, through ``_positive_int``,
        # which clamps a negative to zero. A release written as another member would
        # therefore be invisible to the only reader that exists, and one written as an
        # ALLOW row would RAISE the sum -- so a member here would buy nothing and would
        # cost a migration in this app.
        #
        # The release is recorded instead in ``ApprovalCapacityLedger`` (``approvals``),
        # as a signed row whose ``EntryKind``/``ReleaseReason`` name it, and the reader
        # SUBTRACTS it after the sum. That table also states why it is not an
        # ``ApprovalAuditLog`` row: those are counted exactly by
        # ``sequences/tests/test_step_edit_proposal_supersede.py``.
        #
        # These rows are never edited, deleted or flipped off ALLOW, whatever happens to
        # the queue row they admitted. They are the record of what the policy engine
        # decided, and a release that rewrote them would be a falsified audit trail
        # rather than a refund.

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_policy_decisions",
    )
    run = models.ForeignKey(
        EngineRun,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="policy_decisions",
    )
    step = models.ForeignKey(
        EngineRunStep,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="policy_decisions",
    )
    engine_key = models.SlugField(max_length=80, db_index=True)
    policy_key = models.SlugField(max_length=120, db_index=True)
    policy_category = models.SlugField(max_length=80, blank=True)
    decision = models.CharField(max_length=20, choices=Decision.choices, db_index=True)
    reason_code = models.SlugField(max_length=120, blank=True)
    input_summary = models.JSONField(default=dict, blank=True)
    output_summary = models.JSONField(default=dict, blank=True)
    evidence = models.JSONField(default=list, blank=True)
    decided_by = models.CharField(max_length=80, default="platform_policy")

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["organization", "engine_key", "policy_key"],
                name="command_cen_organiz_cbb55d_idx",
            ),
            models.Index(
                fields=["organization", "decision", "created_at"],
                name="command_cen_organiz_d5a06f_idx",
            ),
            models.Index(
                fields=["run", "policy_key"],
                name="command_cen_run_id_fa171d_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.policy_key}: {self.decision}"


class DataMovementEvent(TimestampedModel):
    """Safe audit record for reads, dry-run writes, blocked writes, and readbacks."""

    class Operation(models.TextChoices):
        READ = "read", "Read"
        DRY_RUN_WRITE = "dry_run_write", "Dry-run Write"
        WRITE = "write", "Write"
        READBACK = "readback", "Readback"
        VALIDATION = "validation", "Validation"

    class Status(models.TextChoices):
        PLANNED = "planned", "Planned"
        SKIPPED = "skipped", "Skipped"
        BLOCKED = "blocked", "Blocked"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_data_movement_events",
    )
    run = models.ForeignKey(
        EngineRun,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="data_movement_events",
    )
    step = models.ForeignKey(
        EngineRunStep,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="data_movement_events",
    )
    engine_key = models.SlugField(max_length=80, db_index=True)
    provider_key = models.SlugField(max_length=80, db_index=True)
    object_type = models.SlugField(max_length=80, blank=True)
    operation = models.CharField(max_length=20, choices=Operation.choices, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, db_index=True)
    mode = models.CharField(max_length=40, default="dry_run", db_index=True)
    idempotency_key = models.CharField(max_length=160, blank=True, db_index=True)
    payload_hash = models.CharField(max_length=128, blank=True, db_index=True)
    lineage_ids = models.JSONField(default=list, blank=True)
    safe_preview = models.JSONField(default=dict, blank=True)
    blocked_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["organization", "engine_key", "provider_key"],
                name="command_cen_organiz_f331b4_idx",
            ),
            models.Index(
                fields=["organization", "operation", "status"],
                name="command_cen_organiz_65debc_idx",
            ),
            models.Index(
                fields=["run", "operation", "status"],
                name="command_cen_run_id_87f8ab_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.provider_key} {self.operation} ({self.status})"


class IntegrationExpectationSet(TimestampedModel):
    """Org-scoped field expectations checked after integration writes/readbacks."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        DISABLED = "disabled", "Disabled"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_integration_expectation_sets",
    )
    engine_key = models.SlugField(max_length=80, db_index=True)
    provider_key = models.SlugField(max_length=80, db_index=True)
    trigger = models.SlugField(max_length=120, db_index=True)
    object_type = models.SlugField(max_length=80, blank=True)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    expected_fields = models.JSONField(default=list, blank=True)
    rules = models.JSONField(default=dict, blank=True)
    severity = models.CharField(
        max_length=20,
        choices=[
            ("info", "Info"),
            ("warning", "Warning"),
            ("error", "Error"),
            ("critical", "Critical"),
        ],
        default="warning",
    )

    class Meta:
        ordering = ["provider_key", "trigger", "name"]
        indexes = [
            models.Index(
                fields=["organization", "provider_key", "trigger", "status"],
                name="command_cen_expect_lookup_idx",
            ),
            models.Index(
                fields=["organization", "engine_key", "status"],
                name="command_cen_expect_engine_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.provider_key}.{self.trigger}: {self.name}"


class ExpectationCheckRun(TimestampedModel):
    """Durable result for one expectation-set evaluation."""

    class Status(models.TextChoices):
        PASSED = "passed", "Passed"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Skipped"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_expectation_check_runs",
    )
    expectation_set = models.ForeignKey(
        IntegrationExpectationSet,
        on_delete=models.CASCADE,
        related_name="check_runs",
    )
    data_movement_event = models.ForeignKey(
        DataMovementEvent,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="expectation_check_runs",
    )
    alert_event = models.ForeignKey(
        "AlertEvent",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="expectation_check_runs",
    )
    engine_key = models.SlugField(max_length=80, db_index=True)
    provider_key = models.SlugField(max_length=80, db_index=True)
    trigger = models.SlugField(max_length=120, db_index=True)
    object_type = models.SlugField(max_length=80, blank=True)
    mode = models.CharField(max_length=40, default="dry_run", db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, db_index=True)
    evaluated_payload = models.JSONField(default=dict, blank=True)
    missing_fields = models.JSONField(default=list, blank=True)
    failed_fields = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["organization", "provider_key", "trigger", "status"],
                name="command_cen_check_lookup_idx",
            ),
            models.Index(
                fields=["data_movement_event", "expectation_set"],
                name="command_cen_check_event_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.provider_key}.{self.trigger}: {self.status}"


class AlertEvent(TimestampedModel):
    """High-signal alert raised by platform services, modules, or engines."""

    class Severity(models.TextChoices):
        INFO = "info", "Info"
        WARNING = "warning", "Warning"
        ERROR = "error", "Error"
        CRITICAL = "critical", "Critical"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        ACKNOWLEDGED = "acknowledged", "Acknowledged"
        RESOLVED = "resolved", "Resolved"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_alert_events",
    )
    run = models.ForeignKey(
        EngineRun,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="alert_events",
    )
    engine_key = models.SlugField(max_length=80, blank=True, db_index=True)
    module_key = models.SlugField(max_length=80, blank=True, db_index=True)
    provider_key = models.SlugField(max_length=80, blank=True, db_index=True)
    dedupe_key = models.CharField(max_length=255, blank=True, default="")
    category = models.SlugField(max_length=80, db_index=True)
    severity = models.CharField(max_length=20, choices=Severity.choices, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    title = models.CharField(max_length=255)
    message = models.TextField(blank=True)
    audience = models.JSONField(default=list, blank=True)
    delivery_preferences = models.JSONField(default=dict, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["organization", "status", "severity"],
                name="command_cen_organiz_97a83e_idx",
            ),
            models.Index(
                fields=["organization", "category", "created_at"],
                name="command_cen_organiz_98cdf5_idx",
            ),
            models.Index(
                fields=["engine_key", "status"],
                name="command_cen_engine__5f2f8d_idx",
            ),
            models.Index(
                fields=["module_key", "status"],
                name="command_cen_module__519be1_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "dedupe_key"],
                condition=~models.Q(dedupe_key=""),
                name="cc_alert_org_dedupe_uniq",
            )
        ]

    def __str__(self) -> str:
        return f"{self.title} ({self.severity})"


class AlertRoute(TimestampedModel):
    """Org-scoped alert routing config; transport sends are authorized separately."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        DISABLED = "disabled", "Disabled"

    class Channel(models.TextChoices):
        COMMAND_CENTER = "command_center", "Command Center"
        EMAIL = "email", "Email"
        SLACK = "slack", "Slack"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_alert_routes",
    )
    contract_key = models.CharField(max_length=160, blank=True, db_index=True)
    channel = models.CharField(max_length=40, choices=Channel.choices, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    min_severity = models.CharField(
        max_length=20,
        choices=AlertEvent.Severity.choices,
        default=AlertEvent.Severity.WARNING,
    )
    engines = models.JSONField(default=list, blank=True)
    audience = models.JSONField(default=list, blank=True)
    target_ref = models.CharField(max_length=255, blank=True)
    config = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_command_center_alert_routes",
    )

    class Meta:
        ordering = ["channel", "contract_key", "created_at"]
        indexes = [
            models.Index(
                fields=["organization", "contract_key", "channel"],
                name="cc_alert_route_lookup_idx",
            ),
            models.Index(
                fields=["organization", "status", "channel"],
                name="cc_alert_route_status_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.contract_key or '*'}:{self.channel} ({self.status})"


class AlertDelivery(TimestampedModel):
    """Durable alert-delivery outbox/readiness record for one alert route/channel."""

    class Status(models.TextChoices):
        PENDING_NO_SEND = "pending_no_send", "Pending - No Send"
        QUEUED = "queued", "Queued"
        BLOCKED = "blocked", "Blocked"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_alert_deliveries",
    )
    alert_event = models.ForeignKey(
        AlertEvent,
        on_delete=models.CASCADE,
        related_name="deliveries",
    )
    route = models.ForeignKey(
        AlertRoute,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="deliveries",
    )
    contract_key = models.CharField(max_length=160, blank=True, db_index=True)
    channel = models.CharField(max_length=40, choices=AlertRoute.Channel.choices, db_index=True)
    status = models.CharField(
        max_length=30,
        choices=Status.choices,
        default=Status.PENDING_NO_SEND,
        db_index=True,
    )
    allowed_to_send = models.BooleanField(default=False)
    blocked_reason = models.CharField(max_length=160, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    idempotency_key = models.CharField(max_length=255, unique=True)
    scheduled_at = models.DateTimeField(null=True, blank=True)
    attempted_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["organization", "status", "channel"],
                name="cc_alert_delivery_status_idx",
            ),
            models.Index(
                fields=["alert_event", "channel"],
                name="cc_alert_delivery_alert_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.alert_event_id}:{self.channel} ({self.status})"


class ScheduledSweepRun(TimestampedModel):
    """Durable completion/readback ledger for scheduled safety sweeps."""

    class Status(models.TextChoices):
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="command_center_scheduled_sweep_runs",
    )
    sweep_key = models.SlugField(max_length=80, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, db_index=True)
    completed_at = models.DateTimeField(db_index=True)
    summary = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["sweep_key"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "sweep_key"],
                name="cc_scheduled_sweep_org_key_uniq",
            )
        ]
        indexes = [
            models.Index(
                fields=["organization", "sweep_key", "completed_at"],
                name="cc_sweep_run_completion_idx",
            ),
            models.Index(
                fields=["organization", "status"],
                name="cc_sweep_run_status_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.organization_id}:{self.sweep_key} ({self.status})"
