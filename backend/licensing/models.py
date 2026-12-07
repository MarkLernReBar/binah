"""Commercial licensing catalog, subscriptions, compiled entitlements, and usage."""

from __future__ import annotations

from django.db import models

from core.models import TimestampedModel


class Feature(TimestampedModel):
    """Sellable or enforceable capability key."""

    key = models.SlugField(max_length=80, unique=True)
    name = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    meter_key = models.SlugField(
        max_length=80,
        blank=True,
        help_text="Optional usage meter key when this feature is quota-bound.",
    )

    class Meta:
        ordering = ["key"]

    def __str__(self) -> str:
        return self.key


class Plan(TimestampedModel):
    slug = models.SlugField(max_length=80, unique=True)
    name = models.CharField(max_length=160)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["slug"]

    def __str__(self) -> str:
        return self.slug


class PlanVersion(TimestampedModel):
    plan = models.ForeignKey(Plan, on_delete=models.CASCADE, related_name="versions")
    version = models.PositiveIntegerField()
    label = models.CharField(max_length=160, blank=True)
    is_published = models.BooleanField(default=True)

    class Meta:
        ordering = ["plan__slug", "-version"]
        constraints = [
            models.UniqueConstraint(
                fields=["plan", "version"],
                name="licensing_plan_version_uniq",
            )
        ]

    def __str__(self) -> str:
        return f"{self.plan.slug} v{self.version}"


class PlanVersionFeature(TimestampedModel):
    plan_version = models.ForeignKey(
        PlanVersion,
        on_delete=models.CASCADE,
        related_name="feature_rows",
    )
    feature = models.ForeignKey(Feature, on_delete=models.CASCADE, related_name="plan_rows")
    enabled = models.BooleanField(default=True)
    monthly_limit = models.BigIntegerField(
        null=True,
        blank=True,
        help_text="Hard monthly quota when meter_key is set on the feature.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["plan_version", "feature"],
                name="licensing_plan_version_feature_uniq",
            )
        ]

    def __str__(self) -> str:
        return f"{self.plan_version} · {self.feature.key}"


class OrganizationSubscription(TimestampedModel):
    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        SUSPENDED = "suspended", "Suspended"
        CANCELLED = "cancelled", "Cancelled"

    organization = models.OneToOneField(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="licensing_subscription",
    )
    plan_version = models.ForeignKey(
        PlanVersion,
        on_delete=models.PROTECT,
        related_name="subscriptions",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ACTIVE,
    )

    class Meta:
        indexes = [
            models.Index(fields=["status"], name="licensing_sub_status_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.organization.slug} → {self.plan_version}"


class EntitlementSnapshot(TimestampedModel):
    """Compiled org entitlements — hot path reads without joining catalog tables."""

    organization = models.OneToOneField(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="entitlement_snapshot",
    )
    plan_version = models.ForeignKey(
        PlanVersion,
        on_delete=models.PROTECT,
        related_name="snapshots",
    )
    features = models.JSONField(default=dict)
    limits = models.JSONField(default=dict)
    sources = models.JSONField(default=dict)
    compiled_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["organization"], name="licensing_snap_org_idx"),
        ]

    def __str__(self) -> str:
        return f"EntitlementSnapshot({self.organization.slug})"


class UsageEvent(TimestampedModel):
    class Outcome(models.TextChoices):
        LEGACY = "legacy", "Legacy"
        PLANNED = "planned", "Planned"
        RESERVED = "reserved", "Reserved"
        COMMITTED = "committed", "Committed"
        FAILED = "failed", "Failed"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="licensing_usage_events",
    )
    meter_key = models.SlugField(max_length=80, db_index=True)
    quantity = models.BigIntegerField(default=1)
    actor_id = models.CharField(max_length=64, blank=True, default="", db_default="")
    system_actor_reason = models.CharField(
        max_length=160,
        blank=True,
        default="",
        db_default="",
    )
    module_key = models.SlugField(max_length=80, blank=True, default="", db_default="")
    engine_key = models.SlugField(max_length=80, blank=True, default="", db_default="")
    capability_key = models.SlugField(
        max_length=120,
        blank=True,
        default="",
        db_default="",
    )
    operation = models.CharField(max_length=120, blank=True, default="", db_default="")
    idempotency_key = models.CharField(
        max_length=255,
        blank=True,
        default="",
        db_default="",
    )
    outcome = models.CharField(
        max_length=16,
        choices=Outcome.choices,
        default=Outcome.LEGACY,
        db_default=Outcome.LEGACY,
    )
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["organization", "meter_key", "created_at"],
                name="licensing_usage_org_meter_idx",
            ),
            models.Index(
                fields=["organization", "module_key", "engine_key", "created_at"],
                name="lic_usage_attribution_idx",
            ),
            models.Index(fields=["outcome"], name="lic_usage_outcome_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "meter_key", "idempotency_key"],
                condition=~models.Q(idempotency_key=""),
                name="lic_usage_idempotency",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(outcome="legacy")
                    | (models.Q(actor_id="") & ~models.Q(system_actor_reason=""))
                    | (~models.Q(actor_id="") & models.Q(system_actor_reason=""))
                ),
                name="lic_usage_actor_source",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(outcome="legacy")
                    | (
                        ~models.Q(module_key="")
                        & ~models.Q(operation="")
                        & ~models.Q(idempotency_key="")
                    )
                ),
                name="lic_usage_context_required",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        outcome__in=("legacy", "reserved", "committed"),
                        quantity__gt=0,
                    )
                    | models.Q(outcome__in=("planned", "failed"), quantity=0)
                ),
                name="lic_usage_quantity_outcome",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.meter_key} x{self.quantity} ({self.organization_id})"


class UsageRollup(TimestampedModel):
    """Monthly meter totals for billing export hot paths."""

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="licensing_usage_rollups",
    )
    meter_key = models.SlugField(max_length=80, db_index=True)
    period_start = models.DateField(db_index=True)
    quantity_total = models.BigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "meter_key", "period_start"],
                name="licensing_usage_rollup_uniq",
            )
        ]
        indexes = [
            models.Index(
                fields=["organization", "meter_key", "period_start"],
                name="licensing_rollup_org_meter_idx",
            )
        ]

    def __str__(self) -> str:
        return f"{self.meter_key} {self.period_start} = {self.quantity_total}"


class UsageReconciliationCheckpoint(TimestampedModel):
    """Durable lease and heartbeat for the singleton reservation reconciler."""

    class Status(models.TextChoices):
        IDLE = "idle", "Idle"
        RUNNING = "running", "Running"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"

    key = models.SlugField(max_length=80, unique=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.IDLE,
    )
    lease_token = models.UUIDField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    last_started_at = models.DateTimeField(null=True, blank=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    last_completed_at = models.DateTimeField(null=True, blank=True)
    last_result = models.JSONField(default=dict, blank=True)

    def __str__(self) -> str:
        return f"{self.key}: {self.status}"


class QuotaPolicy(TimestampedModel):
    """Per-org overage policy for a meter (optional override of plan limits)."""

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="quota_policies",
    )
    meter_key = models.SlugField(max_length=80, db_index=True)
    hard_limit = models.BigIntegerField(null=True, blank=True)
    overage_allowed = models.BooleanField(default=False)
    overage_unit_price_cents = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "meter_key"],
                name="licensing_quota_policy_uniq",
            )
        ]
