"""Licensing-owned service boundary for Command Center plan operations."""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import AbstractContextManager
from typing import Any
from uuid import UUID
from users.models import Organization

from .models import UsageEvent
from .services import (
    UsageContext,
    assign_plan_version_by_id,
    check,
    check_existing,
    quota_remaining,
    record_usage_outcome,
    snapshot_read_once,
    subscription_plan_summary,
)


def command_center_subscription_plan_summary(organization: Any) -> dict[str, Any]:
    return subscription_plan_summary(organization)


def assign_command_center_plan_version_by_id(
    organization: Any,
    plan_version_id: str,
):
    return assign_plan_version_by_id(organization, plan_version_id)


def command_center_entitlement_enabled(organization: Any, feature_key: str) -> bool:
    return check(organization, feature_key)


def command_center_entitlement_read_once() -> AbstractContextManager[None]:
    """A block in which ``command_center_entitlement_enabled`` reads the snapshot once.

    For one operation that checks many feature keys of one organization. The
    remembered snapshot is dropped when the block exits.
    """

    return snapshot_read_once()


def command_center_existing_entitlement_enabled(
    organization: Organization, feature_key: str
) -> bool:
    return check_existing(organization, feature_key)


def command_center_quota_remaining(organization: Any, meter_key: str) -> int | None:
    return quota_remaining(organization, meter_key)


def record_command_center_usage(
    context: UsageContext,
    meter_key: str,
    *,
    quantity: int,
    metadata: dict[str, Any],
    outcome: str,
    enforce_quota: bool = True,
):
    return record_usage_outcome(
        context,
        meter_key,
        quantity=quantity,
        metadata=metadata,
        outcome=outcome,
        enforce_quota=enforce_quota,
    )


def command_center_usage_event_readback(
    *,
    organization: Any,
    engine_key: str,
    event_ids: Iterable[object] = (),
    engine_run_ids: Iterable[object] = (),
    engine_step_ids: Iterable[object] = (),
    limit: int = 250,
) -> list[dict[str, str]]:
    """Return a bounded, content-safe usage projection for platform authority.

    The licensing module retains model/query ownership. Consumers receive only
    immutable identifiers, outcome, meter key, and declared engine lineage
    from usage metadata.
    """

    bounded_limit = max(1, min(int(limit), 250))

    def normalized_uuids(values: Iterable[object], *, field: str) -> tuple[str, ...]:
        normalized: list[str] = []
        seen: set[str] = set()
        for value in values:
            try:
                item = str(UUID(str(value)))
            except (AttributeError, TypeError, ValueError) as exc:
                raise ValueError(f"{field} must contain UUIDs") from exc
            if item in seen:
                continue
            seen.add(item)
            normalized.append(item)
            if len(normalized) >= bounded_limit:
                break
        return tuple(normalized)

    normalized_event_ids = normalized_uuids(event_ids, field="event_ids")
    normalized_run_ids = normalized_uuids(
        engine_run_ids,
        field="engine_run_ids",
    )
    normalized_step_ids = normalized_uuids(
        engine_step_ids,
        field="engine_step_ids",
    )
    query = UsageEvent.objects.filter(
        organization=organization,
        engine_key=str(engine_key or "").strip(),
    )
    if normalized_event_ids:
        query = query.filter(id__in=normalized_event_ids)
    if normalized_run_ids:
        query = query.filter(metadata__engine_run_id__in=normalized_run_ids)
    if normalized_step_ids:
        query = query.filter(metadata__engine_step_id__in=normalized_step_ids)
    if not (normalized_event_ids or normalized_run_ids or normalized_step_ids):
        return []
    return [
        {
            "id": str(event.id),
            "status": str(event.outcome),
            "meter_key": str(event.meter_key),
            "engine_run_id": str((event.metadata or {}).get("engine_run_id") or ""),
            "engine_step_id": str((event.metadata or {}).get("engine_step_id") or ""),
        }
        for event in query.order_by("created_at", "id")[:bounded_limit]
    ]
