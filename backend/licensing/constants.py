"""Catalog keys for licensing MVP (capabilities + nav mirrors + meters)."""

from __future__ import annotations

from licensing.generated_module_catalog import generated_meter_to_capability

# Usage meters recorded on UsageEvent.meter_key
METER_EMAIL_SEND = "email_send"
METER_CRM_TASK_WRITE = "crm_task_write"
METER_AI_TOKENS = "ai_tokens"
METER_VIDEO_RENDER = "video_render"
# Seeded as a standard-plan row in licensing/catalog.py, not a generated module.
METER_WORKSPACE_COLLABORATION_OPERATIONS = "workspace_collaboration.operations"

_CORE_METER_TO_CAPABILITY: dict[str, str] = {
    METER_EMAIL_SEND: "capability_email_send",
    METER_CRM_TASK_WRITE: "tasks_write",
    METER_AI_TOKENS: "capability_ai_tokens",
    METER_VIDEO_RENDER: "capability_video_render",
    METER_WORKSPACE_COLLABORATION_OPERATIONS: "workspace_collaboration.access",
}


def merge_meter_to_capability(core: dict[str, str], generated: dict[str, str]) -> dict[str, str]:
    """Merge meter authorities while rejecting ambiguous generated overrides."""

    collisions = set(core) & set(generated)
    if collisions:
        raise ValueError("duplicate meter mappings: " + ", ".join(sorted(collisions)))
    return {**core, **generated}


METER_TO_CAPABILITY: dict[str, str] = merge_meter_to_capability(
    _CORE_METER_TO_CAPABILITY,
    generated_meter_to_capability(),
)

DEFAULT_PLAN_SLUG = "standard"
