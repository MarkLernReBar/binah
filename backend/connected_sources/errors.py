"""Typed refusals, each carrying a safe machine code and a safe message.

Two rules apply to everything in this module:

1. **A message never contains a credential, a provider payload, or a token.**
   Every message here is a fixed sentence chosen at the raise site. Provider
   errors arrive as a code only (:class:`SourceProviderError`), because an
   adapter's own text is not ours to trust as presentable.
2. **A refusal is not a silent skip.** Callers either translate the cause into an
   honest ``last_status``/``last_error`` on the connection (a provider failure)
   or answer the HTTP request with the matching status (a bad request, a missing
   source, a concurrent change). See ``views.py`` for the mapping.
"""

from __future__ import annotations

#: Longest provider/refusal code written into ``last_error`` or a response body.
MAX_ERROR_CODE_CHARS = 64


class SourceError(Exception):
    """Base class: a connected-source operation was refused."""

    #: The machine code a client or a stored ``last_error`` carries.
    code = "source_error"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = str(message)


class SourceValidationError(SourceError):
    """The request names a provider, locator, or consent this app will not store."""

    code = "invalid_source"


class SourceNotFound(SourceError):
    """No such source in the request's workspace."""

    code = "source_not_found"


class SourceConflict(SourceError):
    """A source for this provider and locator already exists in the workspace."""

    code = "source_conflict"


class SourceDisabled(SourceError):
    """The source is turned off, so nothing may read it or write its status."""

    code = "source_disabled"


class SourceStateChanged(SourceError):
    """The connection moved under this run: disabled, re-keyed, or re-synced.

    Raised from INSIDE the transaction that would have written the checkpoint, so
    the losing run leaves the row exactly as its winner left it. The proposals it
    already made are durable and idempotent; it simply does not own the cursor.
    """

    code = "source_state_changed"


class SourceCredentialError(SourceError):
    """The credential cannot be used: absent, or it cannot be decrypted.

    Never says WHY beyond that, and never echoes any part of the stored token.
    A credential that cannot be read is reported, never treated as "no token" —
    that distinction is what stops a rotated secret from looking like a
    workspace with no key.
    """

    code = "credential_unavailable"


class SourceScopeError(SourceError):
    """The tenant scope could not be bound, so nothing tenant-scoped may run."""

    code = "scope_unavailable"


class SourceProviderUnavailable(SourceError):
    """The provider adapters are not installed in this build."""

    code = "provider_adapters_unavailable"


class SourceProposalRejected(SourceError):
    """The governed review door refused one item; the run continues without it."""

    code = "proposal_rejected"


class SourceProviderError(SourceError):
    """A provider call failed, carrying the adapter's own safe code.

    ``code`` is bounded and sanitized: an adapter is trusted to name a failure
    class (``"rate_limited"``), not to hand us a sentence that might quote a
    request. Anything long or non-token-shaped is replaced with
    ``"provider_error"``.
    """

    code = "provider_error"

    def __init__(self, provider_code: str) -> None:
        safe = _safe_code(provider_code) or "provider_error"
        super().__init__(f"provider call failed: {safe}")
        self.code = safe


def _safe_code(value: object) -> str:
    """A code-shaped string, or ``""`` when the value is not one."""

    text = str(value or "").strip()
    if not text or len(text) > MAX_ERROR_CODE_CHARS:
        return ""
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
    if any(character not in allowed for character in text):
        return ""
    return text


def safe_error_code(exc: BaseException, fallback: str = "source_error") -> str:
    """The code to store or return for ``exc``, never its raw text."""

    code = getattr(exc, "code", "")
    return _safe_code(code) or fallback


__all__ = [
    "MAX_ERROR_CODE_CHARS",
    "SourceConflict",
    "SourceCredentialError",
    "SourceDisabled",
    "SourceError",
    "SourceNotFound",
    "SourceProposalRejected",
    "SourceProviderError",
    "SourceProviderUnavailable",
    "SourceScopeError",
    "SourceStateChanged",
    "SourceValidationError",
    "safe_error_code",
]
