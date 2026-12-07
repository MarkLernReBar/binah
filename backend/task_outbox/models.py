from __future__ import annotations

import re
import uuid
from datetime import datetime

from django.core.exceptions import ValidationError
from django.db import models, router
from django.db.models import Q
from django.utils import timezone

from task_outbox.contracts import (
    WorkLane,
    WorkStatus,
    canonical_json,
    validate_bound_effect_authority_payload,
    validate_principal_payload,
    validate_request_hash,
    validate_task_name,
)

ADMITTED_FIELD_NAMES = frozenset(
    {
        "organization",
        "organization_id",
        "task_name",
        "lane",
        "payload",
        "principal",
        "authority_ref",
        "request_hash",
        "outbox_priority",
        "idempotency_key",
    }
)

DEAD_LETTER_SNAPSHOT_FIELDS = frozenset(
    {
        "outbox_ref",
        "final_attempt_count",
        "final_status",
    }
)
DEAD_LETTER_ERROR_FIELDS = frozenset({"code", "attempt", "at"})
SAFE_ERROR_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,119}$")


class ImmutableAdmissionError(ValueError):
    """Raised when code tries to rewrite the audited admission envelope."""


class TaskOutboxQuerySet(models.QuerySet):
    def update(self, **kwargs):
        forbidden = ADMITTED_FIELD_NAMES.intersection(kwargs)
        if forbidden:
            names = ", ".join(sorted(forbidden))
            raise ImmutableAdmissionError(f"TaskOutbox admitted fields are immutable: {names}")
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        forbidden = ADMITTED_FIELD_NAMES.intersection(fields)
        if forbidden:
            names = ", ".join(sorted(forbidden))
            raise ImmutableAdmissionError(f"TaskOutbox admitted fields are immutable: {names}")
        return super().bulk_update(objs, fields, batch_size=batch_size)


class ImmutableDeadLetterQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if kwargs:
            raise ImmutableAdmissionError("TaskOutboxDeadLetter records are immutable")
        return 0

    def bulk_update(self, objs, fields, batch_size=None):
        if fields:
            raise ImmutableAdmissionError("TaskOutboxDeadLetter records are immutable")
        return 0

    def bulk_create(
        self,
        objs,
        batch_size=None,
        ignore_conflicts=False,
        update_conflicts=False,
        update_fields=None,
        unique_fields=None,
    ):
        objs = list(objs)
        for obj in objs:
            obj.full_clean(validate_unique=False, validate_constraints=False)
        return super().bulk_create(
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )

    def delete(self):
        raise ImmutableAdmissionError("TaskOutboxDeadLetter records are immutable")


class TaskOutbox(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="task_outbox_rows",
    )
    task_name = models.CharField(max_length=255)
    lane = models.CharField(max_length=32, choices=WorkLane.choices)
    payload = models.JSONField(default=dict)
    principal = models.JSONField()
    authority_ref = models.JSONField(null=True, blank=True)
    request_hash = models.CharField(max_length=64)
    idempotency_key = models.CharField(max_length=255, blank=True)
    outbox_priority = models.IntegerField(default=0)

    status = models.CharField(
        max_length=24,
        choices=WorkStatus.choices,
        default=WorkStatus.PENDING,
    )
    available_at = models.DateTimeField(default=timezone.now)
    released_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    attempt_count = models.PositiveIntegerField(default=0)
    safe_error_code = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Tenancy replaces ``objects`` with its ambient-context manager at app
    # startup. Internal outbox state transitions always carry an explicit org
    # and DB alias, so preserve this guard-aware manager for those operations.
    objects = TaskOutboxQuerySet.as_manager()
    all_objects = TaskOutboxQuerySet.as_manager()

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "request_hash"],
                name="taskout_unique_org_request",
            ),
            models.CheckConstraint(
                condition=Q(attempt_count__gte=0),
                name="taskout_attempt_nonnegative",
            ),
            models.CheckConstraint(
                condition=Q(attempt_count__lte=6),
                name="taskout_attempt_max_six",
            ),
            models.CheckConstraint(
                condition=~Q(status=WorkStatus.RUNNING) | Q(lease_expires_at__isnull=False),
                name="taskout_running_has_lease",
            ),
            models.CheckConstraint(
                condition=Q(lane__in=WorkLane.values),
                name="taskout_lane_valid",
            ),
            models.CheckConstraint(
                condition=Q(status__in=WorkStatus.values),
                name="taskout_status_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=[
                    "organization",
                    "lane",
                    "status",
                    "-outbox_priority",
                    "available_at",
                    "created_at",
                    "id",
                ],
                name="taskout_due_tenant_lane_idx",
            ),
            models.Index(
                fields=["organization", "status", "lease_expires_at"],
                name="taskout_lease_tenant_idx",
            ),
            # A provider-health read fetches the newest row for one task name
            # (``ai_learning.interaction_knowledge``); neither index above can
            # serve ``task_name`` equality plus ``created_at`` ordering, so
            # without this the statement scans and sorts the organization's
            # outbox (3,144 ms on staging).
            models.Index(
                fields=["organization", "task_name", "-created_at", "-id"],
                name="taskout_name_created_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.organization_id}:{self.task_name}:{self.id}"

    def clean(self) -> None:
        errors: dict[str, str] = {}
        try:
            self.task_name = validate_task_name(self.task_name)
        except (TypeError, ValueError) as exc:
            errors["task_name"] = str(exc)
        try:
            canonical_json(self.payload)
        except (TypeError, ValueError) as exc:
            errors["payload"] = str(exc)
        try:
            self.principal = validate_principal_payload(self.principal)
        except (TypeError, ValueError) as exc:
            errors["principal"] = str(exc)
        if self.authority_ref is not None:
            try:
                self.authority_ref = validate_bound_effect_authority_payload(self.authority_ref)
                if self.authority_ref["request_hash"] != self.request_hash:
                    raise ValueError(
                        "bound effect authority request_hash must match TaskOutbox request_hash"
                    )
            except (TypeError, ValueError) as exc:
                errors["authority_ref"] = str(exc)
        try:
            self.request_hash = validate_request_hash(self.request_hash)
        except (TypeError, ValueError) as exc:
            errors["request_hash"] = str(exc)
        if isinstance(self.outbox_priority, bool) or not isinstance(self.outbox_priority, int):
            errors["outbox_priority"] = "outbox_priority must be an integer"
        if self.available_at is None or timezone.is_naive(self.available_at):
            errors["available_at"] = "available_at must be a timezone-aware datetime"
        if self.status == WorkStatus.RUNNING and self.lease_expires_at is None:
            errors["lease_expires_at"] = "running work must have a lease expiry"
        if errors:
            raise ValidationError(errors)

    def _assert_admitted_fields_unchanged(self, *, using: str) -> None:
        try:
            persisted = type(self).all_objects.using(using).get(pk=self.pk)
        except type(self).DoesNotExist:
            return
        changed = []
        for field in (
            "organization_id",
            "task_name",
            "lane",
            "payload",
            "principal",
            "authority_ref",
            "request_hash",
            "outbox_priority",
            "idempotency_key",
        ):
            if getattr(self, field) != getattr(persisted, field):
                changed.append(field)
        if changed:
            raise ImmutableAdmissionError(
                "TaskOutbox admitted fields are immutable: " + ", ".join(changed)
            )

    def save(self, *args, **kwargs) -> None:
        using = (
            kwargs.get("using") or self._state.db or router.db_for_write(type(self), instance=self)
        )
        if not self._state.adding and self.pk:
            self._assert_admitted_fields_unchanged(using=using)
        self.full_clean(validate_unique=False, validate_constraints=False)
        super().save(*args, **kwargs)


class GlobalOpsWork(models.Model):
    """System-scoped work, deliberately outside any tenant DB or the control-plane DB.

    D25 A9 (S1) — the dedicated ops store for GLOBAL-scoped admission
    (see :mod:`task_outbox.global_ops`). Genuinely minimal: no ``organization``
    FK (this store is not tenant data), no priority/authority/idempotency
    fields. ``principal`` must always hold a
    :class:`task_outbox.contracts.SystemPrincipal` payload — never a
    ``UserPrincipal`` — and :func:`task_outbox.global_ops.release_due_global`
    re-validates ``principal.name`` against
    ``settings.SYSTEM_PRINCIPAL_ALLOWLIST`` at release time, not merely at
    enqueue time.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    principal = models.JSONField()
    task_name = models.CharField(max_length=255)
    lane = models.CharField(max_length=32, choices=WorkLane.choices)
    # ``blank=True`` because ``{}`` is a legitimate payload (a task with no
    # args) and is this field's own default. Django counts ``{}`` among
    # ``Field.empty_values``, so ``default=dict`` without ``blank=True`` makes
    # ``save()``'s ``full_clean()`` reject the default value it just applied.
    payload = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=24,
        choices=WorkStatus.choices,
        default=WorkStatus.PENDING,
    )
    available_at = models.DateTimeField(default=timezone.now)
    released_at = models.DateTimeField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    attempt_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(attempt_count__gte=0),
                name="globalopswork_attempt_nonnegative",
            ),
            models.CheckConstraint(
                condition=Q(attempt_count__lte=6),
                name="globalopswork_attempt_max_six",
            ),
            models.CheckConstraint(
                condition=Q(lane__in=WorkLane.values),
                name="globalopswork_lane_valid",
            ),
            models.CheckConstraint(
                condition=Q(status__in=WorkStatus.values),
                name="globalopswork_status_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["lane", "status", "available_at", "created_at", "id"],
                name="globalopswork_due_lane_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"global:{self.task_name}:{self.id}"

    def clean(self) -> None:
        errors: dict[str, str] = {}
        try:
            self.task_name = validate_task_name(self.task_name)
        except (TypeError, ValueError) as exc:
            errors["task_name"] = str(exc)
        try:
            canonical_json(self.payload)
        except (TypeError, ValueError) as exc:
            errors["payload"] = str(exc)
        try:
            normalized_principal = validate_principal_payload(self.principal)
            if normalized_principal.get("kind") != "system":
                raise ValueError("GlobalOpsWork.principal must be a SystemPrincipal")
            self.principal = normalized_principal
        except (TypeError, ValueError) as exc:
            errors["principal"] = str(exc)
        if self.available_at is None or timezone.is_naive(self.available_at):
            errors["available_at"] = "available_at must be a timezone-aware datetime"
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs) -> None:
        self.full_clean(validate_unique=False, validate_constraints=False)
        super().save(*args, **kwargs)


class TaskOutboxDeadLetter(models.Model):
    """Immutable, tenant-local record of work poisoned by lease recovery.

    The snapshot deliberately excludes payload and principal data. Operators
    get stable routing and audit identifiers without copying task inputs or
    credentials into a second retention surface.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="task_outbox_dead_letters",
    )
    source_outbox = models.OneToOneField(
        TaskOutbox,
        on_delete=models.PROTECT,
        related_name="dead_letter",
    )
    safe_snapshot = models.JSONField()
    error_history = models.JSONField(default=list)
    poisoned_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = ImmutableDeadLetterQuerySet.as_manager()
    all_objects = ImmutableDeadLetterQuerySet.as_manager()

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [
            models.Index(
                fields=["organization", "poisoned_at", "id"],
                name="taskout_dlq_tenant_time_idx",
            )
        ]

    def clean(self) -> None:
        errors: dict[str, str] = {}
        if self.source_outbox_id and self.organization_id:
            # D22 Site 1b -- THE SILENT CROSS-DATABASE READ. An explicit
            # ``.using()`` bypasses ``DATABASE_ROUTERS`` entirely, and no bind
            # can repair it: ``bind_tenant_database`` sets the tenancy
            # ContextVar, it never re-points the ``"default"`` entry. Both
            # writers of this model hand ``clean()`` an instance whose
            # ``_state.db`` is still ``None`` -- ``sweep.recover_running_row``
            # goes through ``get_or_create`` -> ``create()`` ->
            # ``self.model(**kwargs)`` (FK attnames, so no ``_state`` is
            # inherited from a related object) and ``save()`` runs
            # ``full_clean()`` BEFORE ``super().save()`` assigns the alias,
            # while ``ImmutableDeadLetterQuerySet.bulk_create`` calls
            # ``full_clean()`` directly and never enters ``save()`` at all. So
            # the old ``"default"`` literal fired on EVERY dedicated-tenant
            # poison: the organization/source cross-check below is fail-open
            # (``source_org_id is not None``), which made it silently vacuous,
            # and a dedicated tenant read the shared database.
            #
            # ``_state.db`` stays the FIRST leg because when it is populated it
            # is the stronger answer -- it names the alias this very instance
            # was loaded from. Only the fallback changes.
            #
            # Function-local import, mirroring
            # ``task_outbox.tenant_guard.require_active_organization``: it keeps
            # this model module free of a module-scope edge into the tenancy
            # runtime. At ``TENANT_DB_ROUTING_ENABLED`` off the accessor returns
            # ``DEFAULT_DB_ALIAS`` from its own first leg, so flag-off behaviour
            # is byte-identical to the literal it replaces.
            from tenancy.connection_manager import current_tenant_db_alias

            source_org_id = (
                TaskOutbox.all_objects.using(self._state.db or current_tenant_db_alias())
                .filter(pk=self.source_outbox_id)
                .values_list("organization_id", flat=True)
                .first()
            )
            if source_org_id is not None and source_org_id != self.organization_id:
                errors["organization"] = "dead letter must share its source outbox organization"
        try:
            canonical_json(self.safe_snapshot)
        except (TypeError, ValueError) as exc:
            errors["safe_snapshot"] = str(exc)
        else:
            if not isinstance(self.safe_snapshot, dict):
                errors["safe_snapshot"] = "safe_snapshot must be a JSON object"
            elif set(self.safe_snapshot) != DEAD_LETTER_SNAPSHOT_FIELDS:
                errors["safe_snapshot"] = "safe_snapshot must contain exactly the safe fields"
            else:
                try:
                    snapshot_ref = uuid.UUID(str(self.safe_snapshot["outbox_ref"]))
                except (TypeError, ValueError, AttributeError):
                    snapshot_ref = None
                if snapshot_ref != self.source_outbox_id:
                    errors["safe_snapshot"] = "safe_snapshot outbox_ref must match its source"
                elif self.safe_snapshot["final_attempt_count"] != 6:
                    errors["safe_snapshot"] = "safe_snapshot final attempt must be 6"
                elif self.safe_snapshot["final_status"] != WorkStatus.POISONED:
                    errors["safe_snapshot"] = "safe_snapshot final status must be poisoned"
        try:
            canonical_json(self.error_history)
        except (TypeError, ValueError) as exc:
            errors["error_history"] = str(exc)
        else:
            if not isinstance(self.error_history, list):
                errors["error_history"] = "error_history must be a JSON list"
            else:
                for entry in self.error_history:
                    if not isinstance(entry, dict) or set(entry) - DEAD_LETTER_ERROR_FIELDS:
                        errors["error_history"] = "error_history contains a non-safe entry"
                        break
                    code = entry.get("code")
                    attempt = entry.get("attempt")
                    if not isinstance(code, str) or SAFE_ERROR_CODE_RE.fullmatch(code) is None:
                        errors["error_history"] = "error_history contains an unsafe code"
                        break
                    if (
                        isinstance(attempt, bool)
                        or not isinstance(attempt, int)
                        or not 0 <= attempt <= 6
                    ):
                        errors["error_history"] = "error_history contains an invalid attempt"
                        break
                    occurred_at = entry.get("at")
                    if occurred_at is not None:
                        if not isinstance(occurred_at, str):
                            errors["error_history"] = "error_history contains an invalid timestamp"
                            break
                        try:
                            parsed_at = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
                        except ValueError:
                            parsed_at = None
                        if parsed_at is None or parsed_at.tzinfo is None:
                            errors["error_history"] = "error_history contains an invalid timestamp"
                            break
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs) -> None:
        if not self._state.adding:
            raise ImmutableAdmissionError("TaskOutboxDeadLetter records are immutable")
        self.full_clean(validate_unique=False, validate_constraints=False)
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableAdmissionError("TaskOutboxDeadLetter records are immutable")


class DispatcherSingleFlightLease(models.Model):
    """The cell-wide lease that single-flights one dispatcher job (D25 precondition 9).

    One row per ``(job, shard)`` key while that job runs. ``task_outbox.dispatcher.
    _cell_single_flight`` takes the row with ONE upsert statement and frees it with
    ONE delete statement, so a transaction-mode pooler cannot split the lease the
    way it split the session advisory lock this table replaces. The rows live on
    the dispatcher's ``default`` alias only; the table carries no tenant column
    because a cell job belongs to no organization.

    The table is cell-global. By the 2026-10-18 ruling it carries a role-scoped
    allow-all policy, ``task_outbox_dispatchersingleflightlease_cc_app_access``
    (``FOR ALL TO cc_app USING (true) WITH CHECK (true)``), added by migration
    ``task_outbox/0010_dispatchersingleflightlease_cc_app_policy``. Without it the
    out-of-band trigger leaves row level security on with no policy, and the
    non-owner ``cc_app`` role cannot take the lease.
    """

    key = models.CharField(max_length=255, unique=True)
    lease_token = models.UUIDField()
    lease_expires_at = models.DateTimeField()

    def __str__(self) -> str:
        return f"single-flight:{self.key}"


# EffectLedger lives in its own module (effect_ledger.py) but is imported here
# so it is discoverable the same way as the models above: Django's app
# registry loads this module at startup, and callers can keep using
# `from task_outbox.models import EffectLedger` rather than needing to know
# about the split file.
from task_outbox.effect_ledger import EffectLedger  # noqa: E402,F401
