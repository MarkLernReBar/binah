"""Who the assistant is reading for, and what a Context Profile lens admits.

Everything that decides which pages an assistant may see comes from the server.
The model supplies a question and nothing else:

* the organization comes from the request's tenant bind;
* the actor is the authenticated Django user, never a payload field;
* access grants are resolved from membership and grant assignments, not asserted;
* the Context Profile lens is resolved from the organization's own selected
  profile (``context_profiles.selectors.require_context_profile``), compiled by
  the profile owner, and then judged by ``native_pages_lens_refusal`` below. A
  lens that cannot be evaluated for native pages refuses them rather than
  widening to the whole Brain, and an organization with no selected profile is
  refused the same way instead of being handed an improvised "open" lens.

``native_pages_lens_refusal`` is a direct port of
``ai_agents/aria_copilot_intent_routing.native_pages_lens_refusal``. Its reason
string is part of the contract it shares with the source's Co-pilot read: both
surfaces refuse the same lenses with the same words, so an operator sees the same
explanation whichever assistant they asked.

WHAT A LENS GATES HERE. In the source this refusal gates native Brain pages in the
FINDER (``find_in_brain``), which is a Jev-judged semantic search, and this build
now mounts that finder (:mod:`knowledge_assistant.finder`). So the refusal has one
meaning on both surfaces: ``include_native`` is false and the finder searches the
accepted non-native library only. The accepted-page read underneath
(``brain_reads.search_accepted``) never took a lens: it applies the accepted-only,
visibility and access-grant doors and has no dimension projection to evaluate, so
it is unaffected either way.

WHICH PROFILE, AND WHY THAT IS NOT A GUESS. ``require_context_profile`` is the
organization's own selection rule: the one active default profile bound to this
engine and surface, refused when there is none or when a second one makes the
answer ambiguous. This app names the engine and surface the assistant runs as
(``global_assistant`` / ``aria_platform``) and asks that rule; it never invents a
"first profile" fallback, never accepts a profile reference from a caller, and
never substitutes an empty lens for a profile it could not resolve.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from context_profiles.selectors import (
    ContextProfileSelectionError,
    context_profile_selection_lens,
    require_context_profile,
)
from organization_knowledge.services import (
    READ_PERMISSION,
    KnowledgeAuthorizationError,
    KnowledgeRequestContext,
)
#: Purpose an assistant read declares. It travels into the receipt, so a read
#: taken by this surface is attributable without reading application logs.
ASSISTANT_READ_PURPOSE = "assistant_knowledge_query"
ASSISTANT_FOLLOWUP_PURPOSE = "assistant_knowledge_followup"
ASSISTANT_PROPOSAL_PURPOSE = "assistant_knowledge_proposal"
ASSISTANT_FINDER_PURPOSE = "assistant_knowledge_finder"

#: The engine and surface this assistant runs as. They are the keys the Context
#: Profile owner selects a default with, and they are the SAME pair the source's
#: Platform Assistant surface is provisioned for, so an organization's existing
#: default profile governs this surface too.
ASSISTANT_ENGINE_KEY = "global_assistant"
ASSISTANT_SURFACE_KEY = "aria_platform"

#: Why native pages were not searched, in the words the source's Co-pilot read
#: uses. Kept here so the finder and the scope payload cannot drift apart.
LENS_UNAVAILABLE = "not searched: profile lens unavailable"
LENS_RESTRICTED = "not searched: restricted Context Profile"

#: Longest question the accepted-page search accepts
#: (``organization_knowledge.brain_reads.MAX_QUERY_CHARS``). Repeated here so the
#: view can refuse a question before it opens a transaction, with a message the
#: operator can act on. The finder's limit is the same number
#: (``organization_knowledge.library_search.MAX_QUERY_CHARS``).
MAX_QUESTION_CHARS = 200


def native_pages_lens_refusal(binding: Mapping[str, object]) -> str | None:
    """Why a Context Profile lens does not admit native Brain pages, or None when it does.

    Native pages have no dimension/source projection, so a restrictive source or
    conflict policy cannot be evaluated for them. Only a lens that inherits
    unscoped pages with no include/exclude, no restricting source list, no
    non-positive weight and ``return_partial`` conflicts admits them. Shared by
    the accepted-page read and the finder path, so both refuse the same lenses.
    """

    lens = binding.get("selection_lens")
    if not isinstance(lens, Mapping):
        return LENS_UNAVAILABLE
    dimensions = lens.get("dimensions") or {}
    sources = lens.get("sources") or {}
    conflicts = lens.get("conflicts") or {}
    if (
        not isinstance(dimensions, Mapping) or dimensions.get("inherit_unscoped") is not True
        # The accepted-page door can include source-backed pages and does not
        # expose their profile dimensions. Without an unrestricted lens, a
        # second search could reintroduce excluded source projections.
        or dimensions.get("include") or dimensions.get("exclude")
        or not isinstance(sources, Mapping)
        or any(sources.get(key) for key in ("eligible", "required", "suppressed"))
        or any(
            weight <= 0
            for weights in (
                sources.get("weights") or {},
                binding.get("source_weights") or {},
                binding.get("source_weights_snapshot") or {},
            )
            for weight in weights.values()
        )
        or not isinstance(conflicts, Mapping) or conflicts.get("on_unresolved") != "return_partial"
    ):
        return LENS_RESTRICTED
    return None


@dataclass(frozen=True)
class AssistantContextProfile:
    """The organization's own selected profile, as this surface reads it.

    The lens is the ONE the profile owner compiled. This value carries no
    authority: it narrows what may be searched, and it is never built from a
    caller's input.
    """

    key: str
    name: str
    revision: int
    selection_lens: Mapping[str, Any]

    def as_binding(self) -> dict[str, Any]:
        """The binding shape ``native_pages_lens_refusal`` reads, and nothing more."""

        return {
            "context_profile_key": self.key,
            "context_profile_revision": self.revision,
            "selection_lens": dict(self.selection_lens),
        }

    def as_payload(self) -> dict[str, Any]:
        return {
            "resolved": True,
            "key": self.key,
            "name": self.name,
            "revision": self.revision,
        }


def resolve_organization_context_profile(
    organization: Any,
) -> tuple[AssistantContextProfile | None, str]:
    """The organization's selected default profile for this surface, or why not.

    Returns ``(profile, "")`` on success and ``(None, reason)`` otherwise, where
    ``reason`` is the profile owner's own code (``context_profile_missing``,
    ``context_profile_ambiguous``, ...). A caller must treat ``None`` as
    "no lens", which is what refuses native pages; it is never permission to
    search them.
    """

    try:
        profile = require_context_profile(
            organization=organization,
            engine_key=ASSISTANT_ENGINE_KEY,
            surface_key=ASSISTANT_SURFACE_KEY,
        )
        lens = context_profile_selection_lens(profile)
    except ContextProfileSelectionError as exc:
        return None, exc.reason_code
    return (
        AssistantContextProfile(
            key=str(profile.slug),
            name=str(profile.name),
            revision=int(profile.contract_version),
            selection_lens=dict(lens),
        ),
        "",
    )


@dataclass(frozen=True)
class AssistantScope:
    """One resolved read scope: the reader, the doors, and the limits that bound a read."""

    organization_id: uuid.UUID
    actor_id: str
    access_grants: tuple[str, ...]
    lens_admitted: bool
    lens_refusal: str | None
    context_profile: AssistantContextProfile | None = None
    profile_refusal: str = ""

    def context(
        self,
        *,
        purpose: str,
        request_id: str,
        permissions: Sequence[str] = (READ_PERMISSION,),
    ) -> KnowledgeRequestContext:
        """The trusted request context for one operation of this scope."""

        return KnowledgeRequestContext._build(
            organization=self.organization_id,
            actor_id=self.actor_id,
            permission_scope=permissions,
            purpose=purpose,
            request_id=request_id,
            access_grants=self.access_grants,
        )

    def profile_payload(self) -> dict[str, Any]:
        """The profile this scope resolved, or the reason there was none.

        A surface shows this so an operator can tell "native pages are restricted
        by our profile" apart from "this workspace has not been provisioned".
        """

        if self.context_profile is not None:
            return self.context_profile.as_payload()
        return {
            "resolved": False,
            "key": "",
            "name": "",
            "revision": 0,
            "reason": self.profile_refusal or "context_profile_unavailable",
            "engine": ASSISTANT_ENGINE_KEY,
            "surface": ASSISTANT_SURFACE_KEY,
        }


def actor_id_for(user: Any) -> str:
    """The actor id a knowledge read records; ``""`` when the caller is anonymous."""

    if user is None or not bool(getattr(user, "is_authenticated", False)):
        return ""
    value = getattr(user, "pk", None) or getattr(user, "id", None)
    return str(value) if value else ""


def resolve_assistant_scope(
    *,
    organization: Any,
    user: Any,
) -> AssistantScope:
    """Resolve the read scope for one authenticated assistant turn.

    Refuses rather than defaults: an unauthenticated caller, a missing
    organization, or an actor who is not this organization's member gets no
    scope, and the caller answers 403/404 instead of reading as somebody else.

    There is no ``context_binding`` parameter, deliberately. The scope is the
    only place a lens enters this app, and a lens that could be passed in is a
    lens a caller could widen: the profile is resolved here, from the
    organization, every time.
    """

    from organization_knowledge.access_grants import effective_access_grants

    actor_id = actor_id_for(user)
    if not actor_id:
        raise KnowledgeAuthorizationError("sign in is required")
    organization_id = getattr(organization, "id", None)
    if organization_id is None:
        raise KnowledgeAuthorizationError("an organization scope is required")
    try:
        organization_id = uuid.UUID(str(organization_id))
    except (TypeError, ValueError) as exc:  # pragma: no cover - tenant bind guarantees a UUID
        raise KnowledgeAuthorizationError("organization scope must be a UUID") from exc
    grants = effective_access_grants(organization=organization, actor=user)
    profile, profile_refusal = resolve_organization_context_profile(organization)
    binding = profile.as_binding() if profile is not None else {}
    refusal = native_pages_lens_refusal(binding)
    return AssistantScope(
        organization_id=organization_id,
        actor_id=actor_id,
        access_grants=tuple(grants),
        lens_admitted=refusal is None,
        lens_refusal=refusal,
        context_profile=profile,
        profile_refusal=profile_refusal,
    )


__all__ = [
    "ASSISTANT_ENGINE_KEY",
    "ASSISTANT_FINDER_PURPOSE",
    "ASSISTANT_FOLLOWUP_PURPOSE",
    "ASSISTANT_PROPOSAL_PURPOSE",
    "ASSISTANT_READ_PURPOSE",
    "ASSISTANT_SURFACE_KEY",
    "LENS_RESTRICTED",
    "LENS_UNAVAILABLE",
    "MAX_QUESTION_CHARS",
    "AssistantContextProfile",
    "AssistantScope",
    "actor_id_for",
    "native_pages_lens_refusal",
    "resolve_assistant_scope",
    "resolve_organization_context_profile",
]
