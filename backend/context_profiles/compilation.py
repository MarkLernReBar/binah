"""AgentContextPack compilation for org-scoped Context Profiles."""

from __future__ import annotations

from typing import Any, Mapping

from .models import ContextProfile
from .selectors import resolved_knowledge_context_binding


def _manager(model=ContextProfile):
    """Unscoped manager access, mirroring ``selectors._manager``.

    ``objects`` is replaced by a context-scoped manager in this tree
    (``tenancy.scoping``), which returns ``.none()`` when no ambient organization
    is set. Compilation is reached from workers and commands that have none, so
    a scoped read would compile an EMPTY pack for an organization that has
    profiles -- a silent empty result, not an error. The explicit
    ``organization=`` predicate below is the tenant boundary.
    """

    return getattr(model, "all_objects", model._base_manager)


def compile_agent_context_pack(
    organization,
    *,
    surface: str = "",
    limit: int = 25,
    include_inactive: bool = False,
) -> Mapping[str, Any]:
    """Compile a read-only context pack manifest for agent runs."""
    bounded_limit = max(1, min(int(limit), 100))
    queryset = _manager().filter(
        organization=organization,
    ).order_by("-is_default", "name", "id")
    if not include_inactive:
        queryset = queryset.filter(is_active=True)

    profiles = list(queryset[:bounded_limit])
    sources: list[dict[str, Any]] = []
    for profile in profiles:
        source = profile.to_context_pack_source()
        applies_to = source.get("applies_to_surfaces") or []
        if surface and surface not in applies_to and applies_to:
            continue
        knowledge_binding = resolved_knowledge_context_binding(profile)
        if knowledge_binding:
            source["knowledge_context"] = knowledge_binding
        sources.append(source)

    return {
        "context_pack": {
            "organization_id": str(organization.id),
            "surface": surface,
            "sources": sources,
            "source_count": len(sources),
        },
        "profile_count": len(profiles),
        "capability_action": "read",
    }
