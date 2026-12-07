"""EffectLedger — the A6.9 effect-once uniqueness and receipt substrate.

This module holds a durable, tenant-scoped record proving one external effect
happened at most once, keyed on ``(organization, effect_kind, effect_key)``.
``effect_kind`` is a deliberately independent, free-form vocabulary: it is
NOT the same thing as :class:`task_outbox.contracts.EffectAuthorityKind` (the
policy-authority dispatch key consumed by :mod:`task_outbox.authority`).
Conflating the two would couple an effect-once ledger row to a specific
authority mechanism; this ledger must stay usable by any leaf, authority-gated
or not.

The production boundary in :mod:`task_outbox.effect_once` reserves these rows,
records provider receipts, and replays them on redelivery.  No real provider
or leaf is enrolled merely because the substrate exists.
"""

from __future__ import annotations

import uuid

from django.core.exceptions import ValidationError
from django.db import models


class EffectLedgerQuerySet(models.QuerySet):
    """Queryset used by the reserve and conditional receipt-write boundary."""


class EffectLedger(models.Model):
    """One durable proof that an external effect happened at most once.

    Kept as its own table rather than fields bolted onto
    :class:`task_outbox.models.TaskOutbox`; the key is derived from that
    outbox row's reference, while the receipt can outlive the admission.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="effect_ledger_rows",
    )
    effect_kind = models.CharField(max_length=64)
    effect_key = models.CharField(max_length=255)
    receipt = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Mirrors TaskOutbox's objects/all_objects split: tenancy substitutes
    # ``objects`` with its ambient-context manager at app startup, and
    # ``all_objects`` stays available for explicit-org internal work.
    objects = EffectLedgerQuerySet.as_manager()
    all_objects = EffectLedgerQuerySet.as_manager()

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "effect_kind", "effect_key"],
                name="effectledger_unique_org_kind_key",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.organization_id}:{self.effect_kind}:{self.effect_key}"

    def clean(self) -> None:
        errors: dict[str, str] = {}
        if not isinstance(self.effect_kind, str) or not self.effect_kind.strip():
            errors["effect_kind"] = "effect_kind must not be blank"
        if not isinstance(self.effect_key, str) or not self.effect_key.strip():
            errors["effect_key"] = "effect_key must not be blank"
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs) -> None:
        self.full_clean(validate_unique=False, validate_constraints=False)
        super().save(*args, **kwargs)
