"""The append-only receipt an assistant turn leaves behind.

One row per assistant operation that touched Knowledge: a grounded query, a
finder call, a follow-up by page id, or a submitted proposal. The row is written
once and never updated, which is what makes it usable as evidence: an audit can
count reads, a budget can be spent from the same count, and nothing can rewrite
what an answer said after the fact.

Why a receipt here at all, when Organization Knowledge already writes
``KnowledgeAccessReceipt`` for its governed operations:

* ``KnowledgeAccessReceipt`` answers "what did the knowledge service do for this
  request id". It has no idea a conversation existed, and it is not a place to
  record what a turn *proved* and did not prove about the answer it printed.
* This row is the assistant's answer receipt: which accepted pages were served,
  which page the operator can open, how much of the search allowance the turn
  spent, and which governed read receipt carried the claims. It names that
  governed receipt rather than copying its content, so the two ledgers never
  disagree.

The row stores a question hash and no question text. A question can contain
customer names and personal detail; a receipt needs to prove two turns asked the
same thing, and a hash does that without becoming a second copy of the
conversation.
"""

from __future__ import annotations

import uuid

from django.db import models


class AssistantKnowledgeReceipt(models.Model):
    """One append-only record of an assistant operation over Knowledge."""

    all_objects = models.Manager()

    class Kind(models.TextChoices):
        ANSWER = "answer", "Grounded answer"
        FINDER = "finder", "Finder entry points"
        FOLLOWUP = "followup", "Follow-up by page id"
        PROPOSAL = "proposal", "Submitted proposal"

    class Status(models.TextChoices):
        #: The read returned citable pages.
        SUCCEEDED = "succeeded", "Succeeded"
        #: The read ran and found nothing recorded. Not a failure and not a denial:
        #: the honest empty that an answer must say out loud.
        EMPTY = "empty", "Nothing recorded"
        #: The read stopped on a budget before it kept one claim (slow or oversize).
        TRUNCATED = "truncated", "Truncated"
        #: A policy or scope refusal, including a spent search allowance.
        DENIED = "denied", "Denied"
        #: The operation itself failed after authorization.
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="assistant_knowledge_receipts",
    )
    #: The surface's own conversation id. A turn is attributable to a thread
    #: without storing the thread, which this app does not own.
    conversation_id = models.CharField(max_length=128)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    operation = models.CharField(max_length=64)
    #: Caller-supplied idempotency key, unique per organization. A retry of the
    #: same request returns the stored receipt rather than reading twice.
    request_id = models.CharField(max_length=255)
    actor_id = models.CharField(max_length=255)
    purpose = models.CharField(max_length=255)
    status = models.CharField(max_length=16, choices=Status.choices)
    question_hash = models.CharField(max_length=64, blank=True)
    #: Accepted page ids this turn served, in the order the answer prints them.
    served_page_ids = models.JSONField(default=list, blank=True)
    citations = models.JSONField(default=list, blank=True)
    #: The ``KnowledgeAccessReceipt`` that carried the accepted claims, when the
    #: turn took one. A follow-up by id and a proposal take none.
    knowledge_receipt_id = models.UUIDField(null=True, blank=True)
    budget = models.JSONField(default=dict, blank=True)
    consumption = models.JSONField(default=dict, blank=True)
    #: What this receipt proves and what it does not, machine-readable, because a
    #: demonstration is only honest if its limitation travels with it.
    proves = models.JSONField(default=list, blank=True)
    does_not_prove = models.JSONField(default=list, blank=True)
    #: A typed error (``{"code": ..., "message": ...}``) for a refused turn.
    detail = models.JSONField(default=dict, blank=True)
    latency_ms = models.PositiveIntegerField(default=0)
    object_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "request_id"],
                name="assistant_receipt_request_uniq",
            ),
            models.CheckConstraint(
                condition=~models.Q(request_id=""),
                name="assistant_receipt_request_nonempty",
            ),
            models.CheckConstraint(
                condition=~models.Q(actor_id=""),
                name="assistant_receipt_actor_nonempty",
            ),
            models.CheckConstraint(
                condition=~models.Q(conversation_id=""),
                name="assistant_receipt_conversation_nonempty",
            ),
            models.CheckConstraint(
                condition=~models.Q(operation=""),
                name="assistant_receipt_operation_nonempty",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "kind", "created_at"],
                name="assistant_receipt_kind_idx",
            ),
            models.Index(
                fields=["organization", "conversation_id", "kind"],
                name="assistant_receipt_conv_idx",
            ),
        ]

    def save(self, *args, **kwargs):
        """Refuse an update: the row is evidence, and evidence is written once."""

        if not self._state.adding:
            raise ValueError("Assistant Knowledge receipts are append-only")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):  # pragma: no cover - guard, never a product path
        raise ValueError("Assistant Knowledge receipts are append-only")

    def __str__(self) -> str:
        return f"{self.kind} {self.status} {self.id}"
