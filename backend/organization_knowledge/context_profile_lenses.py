"""Provider-neutral boundary for resolving Context Profile knowledge lenses."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .services import KnowledgeServiceError


@dataclass(frozen=True)
class ResolvedContextProfileLens:
    """The exact profile identity and server-compiled lens needed by this surface."""

    id: str
    slug: str
    name: str
    revision: int
    selection_lens: Mapping[str, Any]


ContextProfileLensResolver = Callable[[Any, str], ResolvedContextProfileLens | None]

_resolver: ContextProfileLensResolver | None = None


def register_context_profile_lens_resolver(resolver: ContextProfileLensResolver) -> None:
    """Install the Brain Training adapter during Django application composition."""

    if not callable(resolver):
        raise TypeError("resolver must be callable")
    global _resolver
    _resolver = resolver


def context_profile_lens_resolver_available() -> bool:
    """Whether a Context Profile lens resolver has been installed.

    Read paths that treat a Brain identity as OPTIONAL context use this to tell
    "no Context Profiles surface is composed here" apart from "the reference did
    not resolve". Without it the only way to ask would be to catch the
    ``KnowledgeServiceError`` raised by :func:`resolve_context_profile_lens`,
    which would swallow a genuine service error into a silently empty identity.
    """

    return _resolver is not None


def resolve_context_profile_lens(
    organization: Any,
    profile_ref: str,
) -> ResolvedContextProfileLens | None:
    """Resolve one tenant-scoped lens without importing its owning module."""

    if _resolver is None:
        raise KnowledgeServiceError("Context Profile lens resolution is unavailable.")
    return _resolver(organization, profile_ref)
