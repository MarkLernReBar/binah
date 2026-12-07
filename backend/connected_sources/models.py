"""Storage for connected sources: one connection, and one receipt per item version.

``SourceConnection``
    One provider + locator a workspace pulls from, its sealed credential, the
    explicit consent to share that material with workspace review, the explicit
    opt-in to model-assisted classification, the checkpoint cursor, and the last
    run's truthful status. ``token_ciphertext`` is a Fernet token
    (``binah_providers.crypto``); the plaintext key is never stored. The column is
    deliberately NOT in any serializer — see ``services.serialize_connection``.

``SourceItemProposal``
    The per-item idempotency ledger AND the provenance record. Keyed by
    ``(connection, external_id)``, it holds the item's stable source id, its
    canonical URL, the hash of the exact content last handed to review, the
    provider's own time for that version, how it was classified, and the
    page/claim that content became. A repeated pull of unchanged content matches
    the hash and proposes nothing (and spends nothing on a model); changed content
    proposes a new page and updates the row. ``rejected_reason`` records a refusal
    by the review door so the same unchanged content is not re-offered on every
    pull. ``changed_at`` is what makes an out-of-order re-delivery unable to
    revert a newer version.

Both tables are tenant tables with a literal ``organization_id``: they take the
policy installed by ``tenancy.0001_enable_organization_rls`` and the scoped
managers ``tenancy`` installs at startup.
"""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import models

from core.models import TimestampedModel

#: How one item's classification was produced. Stored per item version so the
#: API can say "rule-based" without guessing, and so an unchanged item never pays
#: for the same model call twice.
CLASSIFICATION_ENGINES: tuple[str, ...] = ("rules", "model")

#: The model state recorded on a connection and on an item version.
MODEL_STATES: tuple[str, ...] = (
    "not_requested",  # this source has not opted in
    "used",  # a model produced the classification
    "unavailable",  # opted in, but no model answered; rules were used
    "refused_private",  # the text reads as private, so it was not sent
    "budget",  # opted in; this run's model budget was spent
)


class SourceConnection(TimestampedModel):
    """One workspace's connection to one provider locator."""

    class Status(models.TextChoices):
        #: Never pulled. The honest initial state; not a failure.
        NEVER = "never", "Never synced"
        #: A run is in flight. A crash leaves this behind, which is the point.
        RUNNING = "running", "Running"
        SUCCEEDED = "succeeded", "Succeeded"
        #: Bounded pages left, or some items were refused. More work is waiting.
        PARTIAL = "partial", "Partial"
        FAILED = "failed", "Failed"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="source_connections",
    )
    provider = models.CharField(max_length=32)
    #: The normalized locator the provider adapter produced at creation time.
    locator = models.CharField(max_length=500)
    label = models.CharField(max_length=120, blank=True, default="")
    enabled = models.BooleanField(default=True)
    #: Explicit consent, recorded once, to propose this source's material into
    #: workspace review. A source without it is refused at creation.
    share_with_workspace = models.BooleanField(default=False)
    #: Explicit, separate opt-in to send this source's text to the workspace's
    #: configured decision (Jev) and extraction (Aria/compatible) providers. Off
    #: by default: an unopted source is classified by fixed rules only, and no
    #: outbound model call is made for it.
    model_assisted = models.BooleanField(default=False)
    token_ciphertext = models.TextField(blank=True, default="")
    #: sha256 of the ciphertext. Detects a re-keyed credential WITHOUT
    #: decrypting anything, so a run cannot finish against a revoked token.
    token_fingerprint = models.CharField(max_length=64, blank=True, default="")
    #: The checkpoint returned by the provider after the last durable page.
    cursor = models.JSONField(default=dict, blank=True)
    last_status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.NEVER
    )
    #: Newly proposed materials in the last run. Not a count of items seen.
    last_count = models.PositiveIntegerField(default=0)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    #: A safe code (never a provider message, never a token).
    last_error = models.TextField(blank=True, default="")
    #: The last run's model outcome, so "rule-based" and "model unavailable" are
    #: distinguishable on the connection itself rather than inferred.
    model_state = models.CharField(max_length=16, blank=True, default="")
    model_reason = models.CharField(max_length=120, blank=True, default="")
    created_by = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "provider", "locator"],
                name="cs_source_connection_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "enabled"], name="cs_source_org_enabled"
            ),
            # The scheduled fan-out rotates on this, so it is indexed: ordering a
            # few thousand connections by last sync must not sort in memory.
            models.Index(
                fields=["organization", "enabled", "last_synced_at"],
                name="cs_source_rotate",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.provider}:{self.locator}"

    def clean(self) -> None:
        errors: dict[str, str] = {}
        if not str(self.provider or "").strip():
            errors["provider"] = "A provider is required."
        if not str(self.locator or "").strip():
            errors["locator"] = "A locator is required."
        if errors:
            raise ValidationError(errors)


class SourceItemProposal(TimestampedModel):
    """The last content this connection handed to review for one item."""

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="source_item_proposals",
    )
    connection = models.ForeignKey(
        SourceConnection,
        on_delete=models.CASCADE,
        related_name="items",
    )
    #: The provider's own stable id for the item, stored verbatim.
    external_id = models.CharField(max_length=512)
    #: The canonical page the material came from, stored with provenance.
    canonical_url = models.CharField(max_length=1000, blank=True, default="")
    #: sha256 over the canonical content fields; the idempotency key.
    content_hash = models.CharField(max_length=64)
    #: The provider's own time for the version this row describes. A re-delivery
    #: of an OLDER version must never replace a newer one, so it is compared.
    changed_at = models.DateTimeField(null=True, blank=True)
    #: How this version was classified: "model" or "rules", with the model state.
    classification_engine = models.CharField(max_length=16, blank=True, default="")
    model_state = models.CharField(max_length=16, blank=True, default="")
    model_reason = models.CharField(max_length=120, blank=True, default="")
    page_id = models.UUIDField(null=True, blank=True)
    claim_id = models.UUIDField(null=True, blank=True)
    #: How many times this item has produced a NEW proposal for changed content.
    proposal_count = models.PositiveIntegerField(default=1)
    first_proposed_at = models.DateTimeField()
    #: A safe code when the review door refused this content; "" when proposed.
    rejected_reason = models.CharField(max_length=120, blank=True, default="")

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "external_id"],
                name="cs_source_item_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "connection"], name="cs_source_item_org"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.connection_id}:{self.external_id}"

    def clean(self) -> None:
        if (
            self.connection_id
            and self.organization_id
            and self.connection.organization_id != self.organization_id
        ):
            raise ValidationError(
                {"connection": "connection and row organizations must match"}
            )
