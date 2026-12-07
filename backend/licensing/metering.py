"""Usage metering helpers for AI tokens and video renders."""

from __future__ import annotations

import logging
import os
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError

from licensing.constants import METER_AI_TOKENS, METER_VIDEO_RENDER
from licensing.models import UsageEvent
from licensing.services import (
    UsageContext,
    fail_usage_reservation,
    finalize_usage_reservation,
    record_usage_outcome,
    reserve_usage,
)

logger = logging.getLogger(__name__)

_NON_PRODUCTION_ENVIRONMENTS = frozenset(
    {"development", "dev", "local", "test", "testing", "ci"}
)
_ENABLED_VALUES = frozenset({"1", "true", "yes", "on"})


def local_agentic_proof_bypasses_ai_token_quota() -> bool:
    """Return true only for an explicitly enabled local proof runtime."""

    environment = str(getattr(settings, "ENVIRONMENT", "") or "").strip().lower()
    proof_enabled = str(
        os.environ.get("ARIA_LOCAL_AGENTIC_PROOF_ENABLED", "")
    ).strip().lower()
    quota_disabled = str(
        os.environ.get("ARIA_LOCAL_AGENTIC_PROOF_DISABLE_AI_TOKEN_QUOTA", "")
    ).strip().lower()
    return bool(
        settings.DEBUG
        and environment in _NON_PRODUCTION_ENVIRONMENTS
        and proof_enabled in _ENABLED_VALUES
        and quota_disabled in _ENABLED_VALUES
    )


def _agent_usage_context(context_data: dict | None) -> UsageContext | None:
    if not context_data:
        return None
    organization = _resolve_organization(context_data.get("organization"))
    if organization is None:
        return None
    stable_key = str(
        context_data.get("usage_idempotency_key")
        or context_data.get("invocation_id")
        or context_data.get("request_id")
        or ""
    ).strip()
    if not stable_key:
        raise ValueError("AI token usage requires a stable invocation id before execution")
    actor_id = str(context_data.get("user_id") or context_data.get("actor_id") or "").strip()
    return UsageContext(
        organization=organization,
        actor_id=actor_id,
        system_actor_reason=(
            "" if actor_id else str(context_data.get("system_actor_reason") or "deep_agent_runtime")
        ),
        module_key=str(context_data.get("module_key") or "aria_orchestration"),
        engine_key=str(context_data.get("engine_key") or ""),
        capability_key=str(
            context_data.get("capability_key")
            or context_data.get("agent_key")
            or context_data.get("surface")
            or "agent_run"
        ),
        operation=str(context_data.get("usage_operation") or "agent_run"),
        idempotency_key=f"agent-run:{stable_key}",
    )


def preflight_ai_tokens_from_context(context_data: dict | None):
    context = _agent_usage_context(context_data)
    if context is None:
        return None
    reservation_tokens = int(
        (context_data or {}).get("usage_reservation_tokens")
        or getattr(settings, "AI_USAGE_RESERVATION_TOKENS", 8192)
    )
    metadata = {"reservation_tokens": reservation_tokens}
    for source_key, metadata_key in (
        ("command_center_engine_run_id", "engine_run_id"),
        ("engine_run_id", "engine_run_id"),
        ("command_center_engine_step_id", "engine_step_id"),
        ("engine_step_id", "engine_step_id"),
    ):
        value = str((context_data or {}).get(source_key) or "").strip()
        if value and metadata_key not in metadata:
            metadata[metadata_key] = value
    return reserve_usage(
        context,
        METER_AI_TOKENS,
        quantity=reservation_tokens,
        metadata=metadata,
        enforce_quota=not local_agentic_proof_bypasses_ai_token_quota(),
    )


def finalize_ai_tokens_reservation(event_id, tokens: int, *, metadata: dict | None = None):
    return finalize_usage_reservation(event_id, quantity=int(tokens), metadata=metadata)


def _resolve_organization(organization_or_id: Any):
    if organization_or_id is None:
        return None
    from users.models import Organization

    if isinstance(organization_or_id, Organization):
        return organization_or_id
    if isinstance(organization_or_id, dict):
        raw_id = organization_or_id.get("id")
        if raw_id:
            return Organization.objects.filter(id=raw_id).first()
    raw_id = getattr(organization_or_id, "id", organization_or_id)
    try:
        return Organization.objects.filter(id=raw_id).first()
    except (TypeError, ValueError, ValidationError):
        return None


def record_ai_tokens(
    organization_or_id: Any,
    tokens: int,
    *,
    metadata: dict | None = None,
    enforce_quota: bool = True,
    actor_id: str = "",
    system_actor_reason: str = "deep_agent_runtime",
    module_key: str = "aria_orchestration",
    engine_key: str = "",
    capability_key: str = "agent_run",
    operation: str = "agent_run",
    idempotency_key: str,
):
    organization = _resolve_organization(organization_or_id)
    if organization is None or tokens <= 0:
        return
    return record_usage_outcome(
        UsageContext(
            organization=organization,
            actor_id=actor_id,
            system_actor_reason="" if actor_id else system_actor_reason,
            module_key=module_key,
            engine_key=engine_key,
            capability_key=capability_key,
            operation=operation,
            idempotency_key=idempotency_key,
        ),
        METER_AI_TOKENS,
        quantity=int(tokens),
        outcome=UsageEvent.Outcome.COMMITTED,
        metadata=metadata,
        enforce_quota=enforce_quota,
    )


def record_video_render(
    organization_or_id: Any,
    *,
    quantity: int = 1,
    metadata: dict | None = None,
    enforce_quota: bool = True,
    actor_id: str = "",
    system_actor_reason: str = "video_render_worker",
    engine_key: str = "",
    idempotency_key: str = "",
):
    organization = _resolve_organization(organization_or_id)
    if organization is None:
        return None
    usage_metadata = dict(metadata or {})
    stable_key = idempotency_key or str(usage_metadata.get("request_id") or "").strip()
    if not stable_key:
        raise ValueError("video render usage requires request_id or idempotency_key")
    reservation = reserve_video_render(
        organization,
        quantity=quantity,
        metadata=usage_metadata,
        actor_id=actor_id,
        system_actor_reason=system_actor_reason,
        engine_key=engine_key,
        idempotency_key=stable_key,
        enforce_quota=enforce_quota,
    )
    if not reservation.should_execute:
        return reservation.event
    return finalize_usage_reservation(
        reservation.event.id,
        quantity=quantity,
        metadata=usage_metadata,
    )


def reserve_video_render(
    organization_or_id: Any,
    *,
    quantity: int = 1,
    metadata: dict | None = None,
    actor_id: str = "",
    system_actor_reason: str = "video_render_worker",
    engine_key: str = "",
    idempotency_key: str = "",
    enforce_quota: bool = True,
):
    organization = _resolve_organization(organization_or_id)
    if organization is None:
        return None
    usage_metadata = dict(metadata or {})
    stable_key = idempotency_key or str(usage_metadata.get("request_id") or "").strip()
    if not stable_key:
        raise ValueError("video render usage requires request_id or idempotency_key")
    return reserve_usage(
        UsageContext(
            organization=organization,
            actor_id=actor_id,
            system_actor_reason="" if actor_id else system_actor_reason,
            module_key="video_pipeline",
            engine_key=engine_key,
            capability_key="video_render_request",
            operation="render_video",
            idempotency_key=f"video-render:{stable_key}",
        ),
        METER_VIDEO_RENDER,
        quantity=quantity,
        metadata=usage_metadata,
        enforce_quota=enforce_quota,
    )


def finalize_video_render(event_id, *, metadata: dict | None = None):
    return finalize_usage_reservation(event_id, quantity=1, metadata=metadata)


def fail_video_render(event_id, *, reason: str):
    return fail_usage_reservation(event_id, metadata={"failure_reason": reason})


def record_ai_tokens_from_context(
    context_data: dict | None,
    tokens: int,
    *,
    enforce_quota: bool = False,
    idempotency_key: str = "",
):
    if not context_data or tokens <= 0:
        return
    actor_id = str(context_data.get("user_id") or context_data.get("actor_id") or "").strip()
    stable_key = str(
        idempotency_key
        or context_data.get("usage_idempotency_key")
        or context_data.get("invocation_id")
        or context_data.get("request_id")
        or ""
    ).strip()
    if not stable_key:
        raise ValueError("AI token usage requires a stable invocation id")
    return record_ai_tokens(
        context_data.get("organization"),
        tokens,
        actor_id=actor_id,
        system_actor_reason=str(context_data.get("system_actor_reason") or "deep_agent_runtime"),
        module_key=str(context_data.get("module_key") or "aria_orchestration"),
        engine_key=str(context_data.get("engine_key") or ""),
        capability_key=str(
            context_data.get("capability_key")
            or context_data.get("agent_key")
            or context_data.get("surface")
            or "agent_run"
        ),
        operation=str(context_data.get("usage_operation") or "agent_run"),
        idempotency_key=stable_key,
        enforce_quota=enforce_quota,
    )
