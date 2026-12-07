"""Persistent state owned by the provider layer.

Three tables, each answering one question:

``ProviderSettings``
    Which provider, which models and which credential does one organization use?
    One row per organization, keyed by the organization id as a plain UUID. It
    deliberately holds no foreign key: this app must not depend on another
    app's user or tenancy model, so a deployment can host it beside any of them.

``ObservationPeriodRead``
    What did one organization's platform do in one week, against what target?
    Nightly dreaming reads these rows; a surface that already computes weekly
    totals (a capacity projection, a cadence plan) stores them here instead of
    dreaming importing that surface.

``PrivateNote``
    One actor's private note for one agent, with the authority envelope that
    decides who may read it back. The envelope is data, not a check at the call
    site, so a row copied or edited cannot widen its own audience.
"""

from __future__ import annotations

import uuid

from django.core.exceptions import ValidationError
from django.db import models

from .contracts import (
    PRIVATE_MEMORY_AUDIENCE,
    PRIVATE_NOTE_MAX_CHARS,
    PRIVATE_NOTE_MAX_PATH,
    SHARED_MEMORY_AUDIENCE,
)

AUDIENCES = (PRIVATE_MEMORY_AUDIENCE, SHARED_MEMORY_AUDIENCE)


class ProviderSettings(models.Model):
    """One organization's provider configuration."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization_id = models.UUIDField(unique=True, db_index=True)
    provider = models.CharField(max_length=32)
    #: The model used for complex tasks, and the fallback for simple ones.
    model = models.CharField(max_length=200, blank=True)
    #: The cheaper model for small jobs; blank means "use ``model``".
    simple_model = models.CharField(max_length=200, blank=True)
    api_base_url = models.CharField(max_length=500, blank=True)
    is_enabled = models.BooleanField(default=False)
    api_key_ciphertext = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "binah_providers"
        verbose_name = "provider settings"
        verbose_name_plural = "provider settings"

    def __str__(self) -> str:
        state = "enabled" if self.is_enabled else "disabled"
        return f"{self.organization_id} {self.provider or 'unset'} ({state})"

    @property
    def has_api_key(self) -> bool:
        return bool(str(self.api_key_ciphertext or "").strip())

    def set_api_key(self, api_key: str) -> None:
        """Encrypt and hold the key. Empty clears it.

        Raises :class:`~binah_providers.crypto.SecretBackendError` when no secret
        key is configured, so a key is never written in clear.
        """

        from .crypto import encrypt_secret

        self.api_key_ciphertext = encrypt_secret(api_key)

    def get_api_key(self) -> str:
        """The stored key, or ``""`` when none is stored.

        A token that cannot be decrypted raises; it never reads as "no key".
        """

        from .crypto import decrypt_secret

        return decrypt_secret(self.api_key_ciphertext)

    def effective_model(self, task_class: str = "complex") -> str:
        simple = str(self.simple_model or "").strip()
        if str(task_class or "").strip().lower() == "simple" and simple:
            return simple
        return str(self.model or "").strip()

    def clean(self) -> None:
        errors: dict[str, str] = {}
        if not str(self.provider or "").strip():
            errors["provider"] = "A provider is required."
        if not self.effective_model("complex"):
            errors["model"] = "A model is required."
        if errors:
            raise ValidationError(errors)


class ObservationPeriodRead(models.Model):
    """One cited weekly read: a population's actual against its target.

    ``population_size`` counts everybody with any data in the week;
    ``measured_count`` only those measured on every day. The nightly arithmetic
    compares measured totals only, so a partly measured week is a named gap and
    never a pattern.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization_id = models.UUIDField(db_index=True)
    observation_type = models.CharField(max_length=64)
    surface = models.CharField(max_length=64)
    population_id = models.CharField(max_length=80)
    population_size = models.PositiveIntegerField(default=0)
    measured_count = models.PositiveIntegerField(default=0)
    period_start = models.DateField()
    period_end = models.DateField()
    actual = models.FloatField(default=0.0)
    target = models.FloatField(default=0.0)
    #: The week came from a degraded run; dreaming treats it as a named gap.
    outage = models.BooleanField(default=False)
    measured_at = models.DateTimeField()
    #: The stable id dreaming cites. Unique per organization.
    read_id = models.CharField(max_length=200)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "binah_providers"
        constraints = [
            models.UniqueConstraint(
                fields=(
                    "organization_id",
                    "observation_type",
                    "surface",
                    "population_id",
                    "period_start",
                ),
                name="binah_unique_read_per_week",
            )
        ]
        indexes = [
            models.Index(
                fields=("organization_id", "period_start"),
                name="binah_read_org_week",
            )
        ]

    def __str__(self) -> str:
        return f"{self.organization_id} {self.observation_type}/{self.surface} {self.period_start}"


class PrivateNote(models.Model):
    """One actor's note, carrying the envelope that decides who may read it."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization_id = models.UUIDField(db_index=True)
    agent_key = models.CharField(max_length=80)
    #: Empty for shared-audience rows written by a system run.
    actor_key = models.CharField(max_length=120, blank=True)
    audience = models.CharField(max_length=16)
    file_path = models.CharField(max_length=PRIVATE_NOTE_MAX_PATH)
    content = models.TextField()
    envelope = models.JSONField(default=dict)
    source_grants = models.JSONField(default=list)
    expires_at = models.DateTimeField(null=True, blank=True)
    written_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "binah_providers"
        constraints = [
            models.UniqueConstraint(
                fields=("organization_id", "agent_key", "audience", "actor_key", "file_path"),
                name="binah_unique_note_path",
            )
        ]
        indexes = [
            models.Index(
                fields=("organization_id", "agent_key", "audience"),
                name="binah_note_scope",
            )
        ]

    def __str__(self) -> str:
        return f"{self.organization_id} {self.audience} {self.file_path}"

    def clean(self) -> None:
        errors: dict[str, str] = {}
        if self.audience not in AUDIENCES:
            errors["audience"] = f"unknown memory audience {self.audience!r}"
        if len(self.content) > PRIVATE_NOTE_MAX_CHARS:
            errors["content"] = "note content is too large"
        if errors:
            raise ValidationError(errors)
