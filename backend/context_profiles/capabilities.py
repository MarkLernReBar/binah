"""Context Profiles capability handlers."""

from __future__ import annotations

from typing import Any, Mapping

from command_center.capabilities import CapabilityInvocationContext, register_capability_handler

from .compilation import compile_agent_context_pack


class AgentContextPackCompilationReadHandler:
    def invoke(
        self,
        context: CapabilityInvocationContext,
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        return compile_agent_context_pack(
            context.organization,
            surface=str(payload.get("surface") or "").strip(),
            limit=int(payload.get("limit", 25)),
            include_inactive=bool(payload.get("include_inactive", False)),
        )


def register_context_profile_capabilities() -> None:
    register_capability_handler(
        "context_profiles",
        "agent_context_pack_compilation",
        "read",
        AgentContextPackCompilationReadHandler(),
        persistent=True,
    )
