"""Which Knowledge tools an assistant turn is mounted with, and why not.

Ported from the two admission functions in
``ai_agents/platform_chat_service.py``: ``_brain_finder_tools`` and
``_brain_copilot_tools``. In the source the tools are built per run from trusted
runtime state and only for a turn that is allowed to have them; the four
conditions below are exactly the source's, in the same order, and they were
measured decisions rather than caution:

* **no mount** — the assistant cannot read files it was not given, and the finder's
  entries name paths in that mount;
* **knowledge-grounded turn** — the turn's reads are already denied outside the
  grounded packet, so a search tool would be a route around the denial;
* **builder surface** — Policy A: no broad route around a fresh denial;
* **no authenticated reader** — a visibility decision needs a person to decide for.

This build has no chat runtime, so the module's job is narrower than the source's:
it answers what a surface may mount, with the same reasons in the same order, so a
surface that renders a disabled control can say why instead of hiding it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

TOOL_FIND_IN_BRAIN = "find_in_brain"
TOOL_PROPOSE_BRAIN_KNOWLEDGE = "propose_brain_knowledge"
TOOL_READ_PAGE_BY_ID = "read_page_by_id"
TOOL_SEARCH = "knowledge_search"

REASON_UNAUTHENTICATED = "sign in is required"
REASON_KNOWLEDGE_GROUNDED = "this turn is already grounded on a knowledge packet"
REASON_BUILDER_SURFACE = "the builder surface has no broad knowledge route"
REASON_NOT_MOUNTED = "the knowledge mount is not attached to this turn"
REASON_MOUNTED = "mounted"


@dataclass(frozen=True)
class MountDecision:
    """One tool's admission: allowed or not, and the sentence that says why."""

    tool: str
    admitted: bool
    reason: str

    def as_payload(self) -> dict[str, Any]:
        return {"tool": self.tool, "admitted": self.admitted, "reason": self.reason}


@dataclass(frozen=True)
class AssistantMounts:
    """The admission decisions for one assistant turn."""

    decisions: tuple[MountDecision, ...]

    @property
    def admitted(self) -> tuple[MountDecision, ...]:
        return tuple(decision for decision in self.decisions if decision.admitted)

    def decision(self, tool: str) -> MountDecision:
        for decision in self.decisions:
            if decision.tool == tool:
                return decision
        raise KeyError(tool)

    def as_payload(self) -> dict[str, Any]:
        return {
            "tools": {decision.tool: decision.as_payload() for decision in self.decisions},
            "admitted": [decision.tool for decision in self.admitted],
        }


def _refusal(
    *,
    authenticated: bool,
    wiki_mounted: bool,
    knowledge_grounded: bool,
    sequence_builder_surface: bool,
) -> str:
    """The one reason this turn gets no Knowledge tool, or ``""`` when it does."""

    if not authenticated:
        return REASON_UNAUTHENTICATED
    if not wiki_mounted:
        return REASON_NOT_MOUNTED
    if knowledge_grounded:
        return REASON_KNOWLEDGE_GROUNDED
    if sequence_builder_surface:
        return REASON_BUILDER_SURFACE
    return ""


def assistant_mounts(
    *,
    authenticated: bool,
    wiki_mounted: bool,
    knowledge_grounded: bool = False,
    sequence_builder_surface: bool = False,
) -> AssistantMounts:
    """Resolve the mount table for one turn with the source's admission rules.

    The order matters and is not incidental: an unauthenticated caller, an
    unmounted turn, a grounded turn and a builder turn are different refusals, and
    a surface that shows the reason should show the one that actually applies.
    """

    refusal = _refusal(
        authenticated=authenticated,
        wiki_mounted=wiki_mounted,
        knowledge_grounded=knowledge_grounded,
        sequence_builder_surface=sequence_builder_surface,
    )
    admitted = not refusal
    decisions = tuple(
        MountDecision(tool=tool, admitted=admitted, reason=refusal or REASON_MOUNTED)
        for tool in (
            TOOL_SEARCH,
            TOOL_READ_PAGE_BY_ID,
            TOOL_FIND_IN_BRAIN,
            TOOL_PROPOSE_BRAIN_KNOWLEDGE,
        )
    )
    return AssistantMounts(decisions=decisions)


__all__ = [
    "REASON_BUILDER_SURFACE",
    "REASON_KNOWLEDGE_GROUNDED",
    "REASON_MOUNTED",
    "REASON_NOT_MOUNTED",
    "REASON_UNAUTHENTICATED",
    "TOOL_FIND_IN_BRAIN",
    "TOOL_PROPOSE_BRAIN_KNOWLEDGE",
    "TOOL_READ_PAGE_BY_ID",
    "TOOL_SEARCH",
    "AssistantMounts",
    "MountDecision",
    "assistant_mounts",
]
