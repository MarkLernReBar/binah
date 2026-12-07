"""Reads the Brain's "Add Knowledge" paths need from surfaces that Organization Knowledge may not import.

``organization_knowledge`` may not import ``ai_agents``, ``integrations`` or ``research_engine``
(``may_import_from`` in ``dev_harness/surfaces.yaml``). Three Add Knowledge steps still need
something those surfaces own: the organisation's configured model, a public-page reader, and the
actor-private Aria notepad. The dependency is therefore inverted, as for ``dreaming_providers``:
the owning surface registers each port at app startup (``ai_agents.brain_ports``) and the Brain
calls through it.

A port that was never registered fails closed with a plain message. It never falls back to a
stub that looks like it worked.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .services import KnowledgeServiceError

#: Plain reasons a public page could not be read, keyed by the fetch failure the page reader
#: reports. Shared by the Brain view and the registered reader so the wording lives in one place.
PAGE_REASONS = {
    "timeout": "That page took too long to load. Try again, or paste the text.",
    "rate_limited": "The page reader is busy right now. Try again in a minute, or paste the text.",
    "blocked": "That site does not let pages be read automatically. Paste the text instead.",
    "not_found": "That page was not found. Check the address.",
    "empty_render": "That page came back empty (it may need a login). Paste the text instead.",
    "invalid_url": "That does not look like a page that can be read. Check the address.",
}
PAGE_REASON_FALLBACK = "That page could not be read just now. Paste the text instead."
PAGE_READER_UNAVAILABLE = (
    "Reading web pages is not set up for this workspace yet. Paste the page's text instead."
)


class BrainPortNotRegisteredError(KnowledgeServiceError):
    """A Brain port was called before its owning surface registered it."""


@dataclass(frozen=True)
class CompletionEndpoint:
    """The organisation's own chat-completion endpoint, as the owning surface resolved it."""

    provider: str
    api_key: str = ""
    base_url: str = ""
    model: str = ""


CompletionEndpointResolver = Callable[[Any], "tuple[CompletionEndpoint | None, str]"]
PageReaderFactory = Callable[[Any], Callable[[str], str]]
PrivateNoteWriter = Callable[..., "str | None"]

_PORTS: dict[str, Any] = {}

_COMPLETION = "completion_endpoint_resolver"
_PAGE_READER = "page_reader_factory"
_NOTE_WRITER = "private_note_writer"


def _register(name: str, port: Any) -> None:
    if not callable(port):
        raise TypeError(f"the Brain {name} port must be callable")
    # Keyed by name, so a repeated ``ready()`` replaces the entry and never doubles it.
    _PORTS[name] = port


def register_completion_endpoint_resolver(resolver: CompletionEndpointResolver) -> None:
    """Register ``resolver(organization) -> (endpoint or None, reason)``."""

    _register(_COMPLETION, resolver)


def register_page_reader_factory(factory: PageReaderFactory) -> None:
    """Register ``factory(organization) -> read(url) -> text`` for public pages.

    ``read`` raises :class:`organization_knowledge.brain_ingest.IngestError` with the
    ``page_unavailable`` code and a plain reason when the page cannot be read.
    """

    _register(_PAGE_READER, factory)


def register_private_note_writer(writer: PrivateNoteWriter) -> None:
    """Register ``writer(organization=, user=, agent_key=, file_path=, content=, source_grants=)``.

    It returns ``None`` when the note was saved, or the plain reason it was not.
    """

    _register(_NOTE_WRITER, writer)


def resolve_completion_endpoint(organization: Any) -> tuple[CompletionEndpoint | None, str]:
    resolver = _PORTS.get(_COMPLETION)
    if resolver is None:
        return None, "Aria's model is not wired for this workspace."
    return resolver(organization)


def page_reader_for(organization: Any) -> Callable[[str], str] | None:
    """The public-page reader for this organisation, or ``None`` when no reader is registered."""

    factory = _PORTS.get(_PAGE_READER)
    return None if factory is None else factory(organization)


def write_private_note(
    *,
    organization: Any,
    user: Any,
    agent_key: str,
    file_path: str,
    content: str,
    source_grants: Mapping[str, Any] | Any,
) -> str | None:
    writer = _PORTS.get(_NOTE_WRITER)
    if writer is None:
        raise BrainPortNotRegisteredError("private notes are not available on this server yet")
    return writer(
        organization=organization,
        user=user,
        agent_key=agent_key,
        file_path=file_path,
        content=content,
        source_grants=source_grants,
    )


__all__ = [
    "BrainPortNotRegisteredError",
    "CompletionEndpoint",
    "PAGE_READER_UNAVAILABLE",
    "PAGE_REASONS",
    "PAGE_REASON_FALLBACK",
    "page_reader_for",
    "register_completion_endpoint_resolver",
    "register_page_reader_factory",
    "register_private_note_writer",
    "resolve_completion_endpoint",
    "write_private_note",
]
