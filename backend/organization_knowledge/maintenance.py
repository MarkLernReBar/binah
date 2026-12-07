"""Bounded deterministic retention cleanup for source evidence."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from django.db import transaction

from tenancy.connection_manager import current_tenant_db_alias

from .models import KnowledgeObject
from .services import (
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _parse_observed_at,
    _request_hash,
    _validate_context,
    delete,
)
from .lifecycle import _existing_replay, _record_result, _with_receipt


def cleanup_expired(
    context: KnowledgeRequestContext,
    *,
    as_of: datetime,
    limit: int = 100,
) -> dict[str, Any]:
    """Tombstone one ordered retention batch and preserve all invalidation proof."""

    _validate_context(context, write=True)
    as_of = _parse_observed_at(as_of)
    if not 1 <= int(limit) <= 1_000:
        raise KnowledgeServiceError("cleanup limit must be between 1 and 1000")
    request_hash = _request_hash("cleanup_expired", as_of.isoformat(), int(limit))
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        replay = _existing_replay(
            context, operation="cleanup_expired", request_hash=request_hash
        )
        if replay is not None:
            return _with_receipt(*replay)
        rows = list(
            KnowledgeObject.all_objects.filter(
                organization_id=context.organization_id,
                status=KnowledgeObject.Status.ACTIVE,
                retention_until__isnull=False,
                retention_until__lte=as_of,
            ).order_by("retention_until", "id")[: int(limit) + 1]
        )
        selected = rows[: int(limit)]
        tombstones = []
        invalidated = []
        for knowledge_object in selected:
            child = KnowledgeRequestContext._build(
                organization=context.organization_id,
                actor_id=context.actor_id,
                permission_scope=context.permission_scope,
                purpose=context.purpose,
                request_id=f"{context.request_id}:retention:{knowledge_object.id}",
                access_grants=context.access_grants,
            )
            result = delete(
                child,
                provider_key=knowledge_object.provider_key,
                source_ref=knowledge_object.source_ref,
                reason="retention_expired",
                idempotency_key=(
                    f"retention:{knowledge_object.id}:"
                    f"{knowledge_object.retention_until.isoformat()}"
                ),
            )
            tombstones.append(result["tombstone_id"])
            invalidated.extend(result["invalidated_revision_ids"])
        result = {
            "as_of": as_of.isoformat(),
            "processed_object_ids": [str(row.id) for row in selected],
            "tombstone_ids": tombstones,
            "invalidated_revision_ids": sorted(set(invalidated)),
            "has_more": len(rows) > int(limit),
        }
        receipt = _record_result(
            context,
            operation="cleanup_expired",
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=len(selected),
        )
    return _with_receipt(result, receipt)


__all__ = ["cleanup_expired"]
