"""The values that cross this package's boundary, and the errors that refuse cleanly.

Every contract here is a plain dataclass or enum with no Django import, so a
consumer can import the shape without importing this app's models, and a test
can build one by hand.

Two rules are expressed in the types rather than left to callers:

1. A refusal is typed and says what to fix. ``ProviderConfigError`` carries a
   stable ``reason_code``; ``PageUnavailable`` carries a stable ``code`` and a
   sentence a person can act on. No refusal is a blank string.
2. A missing provider is not an empty result. ``resolve_provider_config``
   returns ``None`` only for "not configured" and "switched off"; anything else
   raises, so a caller cannot quietly treat a broken credential as no work.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Protocol, runtime_checkable

# ---------------------------------------------------------------------------
# Providers and task classes
# ---------------------------------------------------------------------------


class ProviderKind(str, Enum):
    """The provider families this layer can speak.

    ``openai_compatible`` and ``nebius`` are addressable only with a base URL;
    ``google`` and ``anthropic`` resolve a model but cannot serve an
    OpenAI-shaped chat-completion request, which is what the completion
    endpoint and the phraser port both need.
    """

    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    OPENROUTER = "openrouter"
    GOOGLE = "google"
    OPENAI_COMPATIBLE = "openai_compatible"
    NEBIUS = "nebius"

    @classmethod
    def coerce(cls, value: Any) -> ProviderKind | None:
        try:
            return cls(str(value or "").strip().lower())
        except ValueError:
            return None


class AgentTaskClass(str, Enum):
    """Which of an organization's two configured models a run should use."""

    SIMPLE = "simple"
    COMPLEX = "complex"


class AgentTaskClassError(ValueError):
    """A workflow name or task class that this layer will not classify silently."""

    def __init__(self, reason_code: str, message: str):
        self.reason_code = reason_code
        super().__init__(message)


#: Workflows this product runs, and the model class each one gets. Closed on
#: purpose: a new workflow needs an explicit entry, so nothing inherits the more
#: expensive model by typing its name.
TASK_CLASS_REGISTRY: Mapping[str, AgentTaskClass] = {
    "BinahAssistant": AgentTaskClass.COMPLEX,
    "DreamingPagePhraser": AgentTaskClass.SIMPLE,
    "BrainIngestSuggestion": AgentTaskClass.SIMPLE,
}


def coerce_agent_task_class(
    value: Any, *, required: bool = False
) -> AgentTaskClass | None:
    """A task class from an enum, its value, or a registered workflow name."""

    if isinstance(value, AgentTaskClass):
        return value
    text = str(value or "").strip()
    if not text:
        if required:
            raise AgentTaskClassError("task_class_missing", "A task class is required.")
        return None
    try:
        return AgentTaskClass(text.lower())
    except ValueError:
        pass
    mapped = TASK_CLASS_REGISTRY.get(text)
    if mapped is not None:
        return mapped
    if required:
        raise AgentTaskClassError(
            "task_class_unknown",
            f"The workflow {text!r} has no declared model class.",
        )
    return None


#: Provider-qualified model prefixes, and whose own prefix each provider owns.
OWN_PROVIDER_MODEL_PREFIXES: Mapping[str, tuple[str, ...]] = {
    "openai": ("openai:",),
    "anthropic": ("anthropic:",),
    "openrouter": ("openrouter:",),
    "google": ("google:", "google_genai:"),
    "openai_compatible": ("openai_compatible:",),
    "nebius": ("nebius:",),
}
ALL_PROVIDER_MODEL_PREFIXES: tuple[str, ...] = (
    "openai:",
    "anthropic:",
    "openrouter:",
    "google:",
    "google_genai:",
    "openai_compatible:",
    "nebius:",
)

OPENROUTER_DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
OPENAI_BARE_MODEL_PREFIXES: tuple[str, ...] = ("gpt-", "o1", "o3", "o4")


class ProviderConfigError(ValueError):
    """A stable provider-configuration failure, safe to show and to log."""

    def __init__(self, reason_code: str, message: str):
        self.reason_code = reason_code
        super().__init__(message)


@dataclass(frozen=True)
class ProviderConfig:
    """One organization's resolved model: which provider, which model, which key.

    ``simple_model`` is separate because the platform configures a cheaper model
    for small jobs. When it is blank a simple task falls back to the complex
    model, and ``model_fallback_from_blank`` records that so a receipt can say
    which model actually ran.
    """

    provider: str
    model: str
    api_key: str
    api_base_url: str = ""
    task_class: AgentTaskClass = AgentTaskClass.COMPLEX
    model_fallback_from_blank: bool = False

    def __post_init__(self) -> None:
        if self.provider not in {kind.value for kind in ProviderKind}:
            raise ProviderConfigError(
                "provider_unsupported", "The provider is not supported."
            )

    @property
    def deepagents_model(self) -> str:
        """The model name as a provider-qualified runtime string."""

        value = str(self.model or "").strip()
        if self.provider == "anthropic":
            stripped = _strip_model_prefix(value, ("anthropic:",))
            return f"anthropic:{stripped}" if stripped else value
        own = OWN_PROVIDER_MODEL_PREFIXES.get(self.provider, ())
        if own:
            return _strip_model_prefix(value, own)
        return value

    @property
    def openai_compatible_base_url(self) -> str:
        return str(self.api_base_url or "").strip()


def _strip_model_prefix(model: Any, prefixes: tuple[str, ...]) -> str:
    value = str(model or "").strip()
    lowered = value.lower()
    for prefix in prefixes:
        if lowered.startswith(prefix):
            return value[len(prefix) :].strip()
    return value


def openai_model_name(
    model: Any,
    *,
    base_url: str = "",
    force_openrouter: bool = False,
    default_model: str = "",
) -> str:
    """An OpenAI-shaped model id, adding ``openai/`` for bare models on OpenRouter."""

    value = _strip_model_prefix(model, ("openai:", "openrouter:"))
    resolved = value or str(default_model or "").strip()
    if not resolved:
        raise ProviderConfigError("model_missing", "The provider model is not configured.")
    host = openrouter_host(base_url)
    if (
        (force_openrouter or host == "openrouter.ai")
        and "/" not in resolved
        and resolved.lower().startswith(OPENAI_BARE_MODEL_PREFIXES)
    ):
        return f"openai/{resolved}"
    return resolved


def openrouter_host(base_url: str) -> str:
    from urllib.parse import urlsplit

    try:
        return str(urlsplit(str(base_url or "").strip()).hostname or "").lower()
    except ValueError:
        return ""


@dataclass(frozen=True)
class CompletionEndpoint:
    """A chat-completion endpoint an owning surface has resolved for one organization."""

    provider: str
    api_key: str = field(default="", repr=False)
    base_url: str = ""
    model: str = ""


# ---------------------------------------------------------------------------
# Public-page reading
# ---------------------------------------------------------------------------

#: Plain reasons a public page could not be read, keyed by the typed fetch
#: failure. Shared by every caller so the wording lives in one place.
PAGE_REASONS: Mapping[str, str] = {
    "timeout": "That page took too long to load. Try again, or paste the text.",
    "rate_limited": "The page reader is busy right now. Try again in a minute, or paste the text.",
    "blocked": "That site does not let pages be read automatically. Paste the text instead.",
    "not_found": "That page was not found. Check the address.",
    "empty_render": "That page came back empty (it may need a login). Paste the text instead.",
    "invalid_url": "That does not look like a page that can be read. Check the address.",
    "too_large": "That page is too large to read. Paste the part that matters instead.",
    "transport_error": "That page could not be read just now. Paste the text instead.",
    "provider_error": "The page reader failed on its side. Try again, or paste the text.",
    "budget_exhausted": "That page took too many hops to read. Check the address.",
}
PAGE_REASON_FALLBACK = "That page could not be read just now. Paste the text instead."
PAGE_READER_UNAVAILABLE = (
    "Reading web pages is not set up for this workspace yet. Paste the page's text instead."
)


class PageUnavailable(RuntimeError):
    """A public page could not be read, with a stable code and a human reason."""

    def __init__(self, code: str, message: str):
        self.code = str(code)
        super().__init__(str(message))

    @property
    def reason_text(self) -> str:
        return PAGE_REASONS.get(self.code, PAGE_REASON_FALLBACK)


# ---------------------------------------------------------------------------
# Private memory
# ---------------------------------------------------------------------------

PRIVATE_MEMORY_AUDIENCE = "private"
SHARED_MEMORY_AUDIENCE = "shared"
AGENT_NOTEPAD_NAMESPACE_ROOT = "agent-memory"
AGENT_SHARED_MEMORY_NAMESPACE_ROOT = "agent-shared-memory"
MEMORY_AUTHORITY_SCHEMA_VERSION = "agent-memory-authority.v1"
SYSTEM_ACTOR_SEGMENT = "system"

PRIVATE_NOTE_MAX_CHARS = 100_000
PRIVATE_NOTE_MAX_PATH = 400


@dataclass(frozen=True)
class NoteWriteResult:
    """Saved, or not saved and why. ``error`` is None exactly when the note exists."""

    file_path: str
    error: str | None = None
    written_at: datetime | None = None

    @property
    def saved(self) -> bool:
        return self.error is None


@dataclass(frozen=True)
class NoteReadResult:
    """The note's text, or the same not-found message a missing file gets."""

    file_path: str
    content: str | None = None
    error: str | None = None
    source_grants: tuple[str, ...] = ()

    @property
    def found(self) -> bool:
        return self.content is not None and self.error is None


# ---------------------------------------------------------------------------
# Dreaming
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PhrasingRequest:
    """One page the phraser is asked about: its slug, title and a bounded excerpt."""

    slug: str
    title: str
    text: str


@dataclass(frozen=True, slots=True)
class PhrasingResult:
    """Other ways of asking, by page slug, and how many model turns it took."""

    phrases: Mapping[str, Sequence[str]]
    model_turns: int


class PhrasingUnavailableError(RuntimeError):
    """The phraser could not run. Never turned into invented phrasing."""


class DreamingConfigError(ValueError):
    """Dreaming settings that cannot be used as given."""


class DreamingRefused(RuntimeError):
    """A night cannot start. The message names the missing switch or registration."""


# ---------------------------------------------------------------------------
# Ingestion port shapes
# ---------------------------------------------------------------------------

#: The three ports the knowledge surface calls. Kept here as protocols so this
#: package can implement and test them without importing the consumer.
@runtime_checkable
class CompletionEndpointResolver(Protocol):
    def __call__(self, organization: Any) -> tuple[CompletionEndpoint | None, str]: ...


@runtime_checkable
class PageReaderFactory(Protocol):
    def __call__(self, organization: Any) -> PageReader: ...


@runtime_checkable
class PageReader(Protocol):
    def __call__(self, url: str) -> str: ...


@runtime_checkable
class PrivateNoteWriter(Protocol):
    def __call__(
        self,
        *,
        organization: Any,
        user: Any,
        agent_key: str,
        file_path: str,
        content: str,
        source_grants: Any,
    ) -> str | None: ...


__all__ = [
    "AGENT_NOTEPAD_NAMESPACE_ROOT",
    "AGENT_SHARED_MEMORY_NAMESPACE_ROOT",
    "ALL_PROVIDER_MODEL_PREFIXES",
    "AgentTaskClass",
    "AgentTaskClassError",
    "CompletionEndpoint",
    "CompletionEndpointResolver",
    "DreamingConfigError",
    "DreamingRefused",
    "MEMORY_AUTHORITY_SCHEMA_VERSION",
    "OWN_PROVIDER_MODEL_PREFIXES",
    "OPENROUTER_DEFAULT_BASE_URL",
    "PAGE_REASONS",
    "PAGE_READER_UNAVAILABLE",
    "PAGE_REASON_FALLBACK",
    "PRIVATE_MEMORY_AUDIENCE",
    "PRIVATE_NOTE_MAX_CHARS",
    "PRIVATE_NOTE_MAX_PATH",
    "PageReader",
    "PageReaderFactory",
    "PageUnavailable",
    "PhrasingRequest",
    "PhrasingResult",
    "PhrasingUnavailableError",
    "PrivateNoteWriter",
    "NoteReadResult",
    "NoteWriteResult",
    "ProviderConfig",
    "ProviderConfigError",
    "ProviderKind",
    "SHARED_MEMORY_AUDIENCE",
    "SYSTEM_ACTOR_SEGMENT",
    "TASK_CLASS_REGISTRY",
    "coerce_agent_task_class",
    "openai_model_name",
    "openrouter_host",
]
