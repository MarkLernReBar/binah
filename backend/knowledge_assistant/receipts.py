"""Write, read and count the assistant's Knowledge receipts.

Every function here takes an :class:`~knowledge_assistant.scope.AssistantScope`
and derives its tenant from it. No function takes an organization id from a
request payload: the scope carries the one the request is bound to.

The read binds ``app.org_id`` before it touches the table. Organization
Knowledge's receipt table is protected by strict row-level security, and this
app's table is created with the same policy (see the migration), so a read with
no bind returns nothing rather than another tenant's rows.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from django.db import transaction
from tenancy.connection_manager import current_tenant_db_alias

from organization_knowledge.services import (
    KnowledgeNotFound,
    _bind_database_scope,
)

from .models import AssistantKnowledgeReceipt
from .scope import AssistantScope

#: Receipts one page of the list endpoint returns. Bounded because the log only
#: grows; a caller that needs more pages with ``before``.
MAX_RECEIPTS_PER_PAGE = 50


def count_operations(
    *,
    scope: AssistantScope,
    conversation_id: str,
    kind: str | Sequence[str],
) -> int:
    """How many operations of ``kind`` this conversation already took.

    ``kind`` is one receipt kind, or several when one allowance bounds more than one
    route (``budget.SEARCH_KINDS``: the accepted-page read and the finder share the
    search allowance, so a conversation that spent three searches one way has one
    left whichever way it asks next).

    Counted from the receipts themselves. A separate counter column is what
    drifts: it can be incremented without the row, or the row written without the
    counter, and then the budget in force and the budget an audit can reconstruct
    are two different numbers.

    A ``denied`` receipt is not counted: a refusal is recorded so the turn leaves
    evidence, but a refusal spent no allowance. Counting it would let a caller
    exhaust a conversation by being refused.
    """

    kinds = (kind,) if isinstance(kind, str) else tuple(str(item) for item in kind)
    if not kinds:
        raise ValueError("count_operations requires at least one receipt kind")

    context = scope.context(
        purpose="assistant_knowledge_budget_count",
        request_id=f"assistant-budget:{uuid.uuid4().hex}",
    )
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        return (
            AssistantKnowledgeReceipt.all_objects.using(alias)
            .filter(
                organization_id=scope.organization_id,
                conversation_id=conversation_id,
                kind__in=kinds,
            )
            .exclude(status=AssistantKnowledgeReceipt.Status.DENIED)
            .count()
        )


def record_receipt(
    *,
    scope: AssistantScope,
    conversation_id: str,
    kind: str,
    operation: str,
    request_id: str,
    purpose: str,
    status: str,
    question_hash: str = "",
    served_page_ids: Sequence[str] = (),
    citations: Sequence[Mapping[str, Any]] = (),
    knowledge_receipt_id: uuid.UUID | str | None = None,
    budget: Mapping[str, Any] | None = None,
    consumption: Mapping[str, Any] | None = None,
    proves: Sequence[str] = (),
    does_not_prove: Sequence[str] = (),
    detail: Mapping[str, Any] | None = None,
    latency_ms: int = 0,
    object_count: int = 0,
) -> AssistantKnowledgeReceipt:
    """Append one receipt, or return the stored one when ``request_id`` repeats.

    The repeat is the same tenant and the same request id, which the unique
    constraint holds to one row. Returning the stored row rather than raising
    makes a retried request idempotent: the caller sees the answer it already
    had, and the allowance is not spent twice.
    """

    context = scope.context(purpose=purpose, request_id=request_id)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        existing = (
            AssistantKnowledgeReceipt.all_objects.using(alias)
            .filter(organization_id=scope.organization_id, request_id=request_id)
            .first()
        )
        if existing is not None:
            return existing
        row = AssistantKnowledgeReceipt(
            organization_id=scope.organization_id,
            conversation_id=conversation_id,
            kind=kind,
            operation=operation,
            request_id=request_id,
            actor_id=scope.actor_id,
            purpose=purpose,
            status=status,
            question_hash=question_hash,
            served_page_ids=[str(value) for value in served_page_ids],
            citations=[dict(citation) for citation in citations],
            knowledge_receipt_id=(
                uuid.UUID(str(knowledge_receipt_id)) if knowledge_receipt_id else None
            ),
            budget=dict(budget or {}),
            consumption=dict(consumption or {}),
            proves=[str(item) for item in proves],
            does_not_prove=[str(item) for item in does_not_prove],
            detail=dict(detail or {}),
            latency_ms=int(latency_ms),
            object_count=int(object_count),
        )
        row.save(using=alias)
        return row


def receipt_payload(row: AssistantKnowledgeReceipt) -> dict[str, Any]:
    """One receipt as the API returns it. No question text: the row has none."""

    return {
        "receipt_id": str(row.id),
        "view": "historical_record",
        "kind": row.kind,
        "operation": row.operation,
        "status": row.status,
        "conversation_id": row.conversation_id,
        "actor_id": row.actor_id,
        "purpose": row.purpose,
        "question_hash": row.question_hash,
        "served_page_ids": list(row.served_page_ids or []),
        "citations": list(row.citations or []),
        "knowledge_receipt_id": (
            str(row.knowledge_receipt_id) if row.knowledge_receipt_id else None
        ),
        "budget": dict(row.budget or {}),
        "consumption": dict(row.consumption or {}),
        "proves": list(row.proves or []),
        "does_not_prove": list(row.does_not_prove or []),
        "detail": dict(row.detail or {}),
        "latency_ms": row.latency_ms,
        "object_count": row.object_count,
        "created_at": row.created_at.isoformat(),
    }


def find_by_request_id(
    *,
    scope: AssistantScope,
    request_id: str,
    kind: str,
) -> dict[str, Any] | None:
    """The receipt a repeated request id already produced, or ``None``.

    A retried request returns the answer it already had: reading again would spend
    the conversation's search allowance twice for one question, and would let two
    different answers share one idempotency key.
    """

    context = scope.context(
        purpose="assistant_knowledge_receipt_replay",
        request_id=f"assistant-replay:{request_id}",
    )
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        row = (
            AssistantKnowledgeReceipt.all_objects.using(alias)
            .filter(
                organization_id=scope.organization_id,
                request_id=request_id,
                kind=kind,
            )
            .first()
        )
        return receipt_payload(row) if row is not None else None


def read_receipt(
    *,
    scope: AssistantScope,
    receipt_id: str | uuid.UUID,
) -> dict[str, Any]:
    """One receipt of this tenant, or ``KnowledgeNotFound``.

    A receipt of another tenant is "not found", not "forbidden": the two answers
    differ only in what they tell a prober, and the product has no reason to
    confirm that an id it will not serve exists.
    """

    try:
        identity = uuid.UUID(str(receipt_id))
    except (TypeError, ValueError) as exc:
        raise KnowledgeNotFound("receipt not found") from exc
    context = scope.context(
        purpose="assistant_knowledge_receipt_read",
        request_id=f"assistant-receipt:{identity}",
    )
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        row = (
            AssistantKnowledgeReceipt.all_objects.using(alias)
            .filter(organization_id=scope.organization_id, id=identity)
            .first()
        )
        if row is None:
            raise KnowledgeNotFound("receipt not found")
        return receipt_payload(row)


def list_receipts(
    *,
    scope: AssistantScope,
    conversation_id: str = "",
    kind: str = "",
    limit: int = 20,
    before: str = "",
) -> list[dict[str, Any]]:
    """A bounded page of this tenant's assistant receipts, newest first."""

    context = scope.context(
        purpose="assistant_knowledge_receipt_list",
        request_id=f"assistant-receipt-list:{uuid.uuid4().hex}",
    )
    bounded = max(1, min(int(limit), MAX_RECEIPTS_PER_PAGE))
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        queryset = AssistantKnowledgeReceipt.all_objects.using(alias).filter(
            organization_id=scope.organization_id
        )
        if conversation_id:
            queryset = queryset.filter(conversation_id=conversation_id)
        if kind:
            queryset = queryset.filter(kind=kind)
        if before:
            try:
                cursor = uuid.UUID(str(before))
            except (TypeError, ValueError) as exc:
                raise KnowledgeNotFound("receipt cursor not found") from exc
            anchor = queryset.filter(id=cursor).values_list("created_at", flat=True).first()
            if anchor is None:
                raise KnowledgeNotFound("receipt cursor not found")
            queryset = queryset.filter(created_at__lt=anchor)
        return [receipt_payload(row) for row in queryset.order_by("-created_at")[:bounded]]


def stopwatch() -> float:
    """A monotonic start mark, for the latency a receipt records."""

    return time.monotonic()


def elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


__all__ = [
    "MAX_RECEIPTS_PER_PAGE",
    "count_operations",
    "elapsed_ms",
    "find_by_request_id",
    "list_receipts",
    "read_receipt",
    "receipt_payload",
    "record_receipt",
    "stopwatch",
]
