"""The values that cross the provider boundary, and what a refusal looks like.

Three rules are expressed in the types rather than left to callers, because a
caller that has to remember them will eventually forget one:

1. **A refusal is typed.** :class:`ProviderError` always carries a stable
   ``code`` from :data:`ERROR_CODES`, and its message never contains a
   credential or a response body. A provider failure that arrived as a bare
   ``httpx`` exception, an ``KeyError`` or an empty page would be indistinguishable
   from "there was nothing to read", which is the one confusion this layer must
   not allow.
2. **A page says what happened to the boundary.** :class:`PullPage` carries the
   items, the cursor for the next call, and ``has_more``. The cursor is a
   checkpoint, not a promise: it is valid after a successful final page, and it
   is the only thing the next call needs in order to continue.
3. **Provenance is on every item.** :class:`SourceItem` requires the provider's
   own identity (``external_id``), a title, the text, a URL on the provider and
   the time the provider says the item changed. A consumer that stores an item
   can always answer "where did this come from, and when did it change".

Nothing here imports Django: the provider layer is a plain library, so it can be
tested without a database and used by a worker that has no request.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

#: Stable refusal codes. One value per next action an operator can take.
#:
#: ``locator_invalid``       the identifier is malformed; re-enter it
#: ``locator_not_public``    it names a DM, a private channel or a private repo
#: ``locator_unsupported``   it names a kind of thing this adapter cannot read
#: ``locator_not_found``     it is well formed but the provider has no such thing
#: ``token_missing``         this provider needs a credential and got none
#: ``token_invalid``         the provider rejected the credential
#: ``token_expired``         the credential was valid and is not any more
#: ``insufficient_scope``    the credential does not grant the read
#: ``not_member``            the credential is real but not in this channel
#: ``rate_limited``          provider asked us to wait; ``retry_after`` says how long
#: ``cursor_expired``        the checkpoint is no longer accepted; restart from the start
#: ``cursor_invalid``        the checkpoint is not a checkpoint this adapter wrote
#: ``invalid_request``       the provider refused the request's shape
#: ``response_invalid``      the provider answered with something that is not its API
#: ``provider_unavailable``  the provider is down or unreachable
#: ``transport_error``       the connection failed before a response was read
#: ``provider_unknown``      the caller named a provider this build does not have
ERROR_CODES: dict[str, str] = {
    "locator_invalid": "That identifier is not in the form this source expects.",
    "locator_not_public": "Only public material can be connected.",
    "locator_unsupported": "That kind of item cannot be connected.",
    "locator_not_found": "That was not found on the provider.",
    "token_missing": "This source needs a credential.",
    "token_invalid": "The provider rejected the credential.",
    "token_expired": "The credential is no longer valid. Add a new one.",
    "insufficient_scope": "The credential is valid but cannot read this.",
    "not_member": "The credential is valid but is not a member of this channel.",
    "rate_limited": "The provider asked us to wait before reading again.",
    "cursor_expired": "That reading checkpoint is too old. Restart the read.",
    "cursor_invalid": "That reading checkpoint cannot be used.",
    "invalid_request": "The provider refused the request.",
    "response_invalid": "The provider answered with something unexpected.",
    "provider_unavailable": "The provider was unavailable.",
    "transport_error": "The provider could not be reached.",
    "provider_unknown": "There is no adapter for that provider.",
}

#: Headers a provider's own error never carries into a message: a credential
#: reaches a provider in exactly one header, and nothing here may echo it.
_SECRET_MARKERS = ("authorization", "token", "cookie", "bearer", "pat-", "xoxb-", "xoxp-")


def redact(text: str) -> str:
    """Drop any line that looks like it is carrying a credential.

    Provider messages are pasted into logs and into operator-facing error text.
    A body that happens to echo the ``Authorization`` header therefore has to be
    stripped *before* the text is stored, not filtered at the display site.
    """

    out: list[str] = []
    for line in str(text or "").splitlines():
        lowered = line.lower()
        if any(marker in lowered for marker in _SECRET_MARKERS):
            continue
        out.append(line)
    return " ".join(part.strip() for part in out if part.strip())


class ProviderError(RuntimeError):
    """A refusal with a stable ``code``, a safe sentence, and no credential.

    ``code`` is the contract. ``detail`` is for a person reading a log line: it
    is bounded, and it never contains a token, an ``Authorization`` header or a
    provider response body.
    """

    def __init__(
        self,
        code: str,
        detail: str = "",
        *,
        status: int = 0,
        retry_after: float | None = None,
    ) -> None:
        self.code = str(code or "provider_unavailable")
        self.status = int(status or 0)
        self.retry_after = retry_after
        self.detail = redact(detail)[:400]
        message = f"{self.code}: {self.detail}" if self.detail else self.code
        super().__init__(message)

    @property
    def sentence(self) -> str:
        """What to show a person next to the field they filled in."""

        return ERROR_CODES.get(self.code, ERROR_CODES["provider_unavailable"])

    def as_dict(self) -> dict[str, Any]:
        """The shape the HTTP layer stores in ``last_error``."""

        return {
            "code": self.code,
            "message": self.sentence,
            "status": self.status,
            "retry_after": self.retry_after,
        }


@dataclass(frozen=True)
class SourceItem:
    """One piece of provider material, with the identity and time it arrived with.

    ``external_id`` is the provider's own identity and is stable across syncs, so
    a consumer can recognise a re-delivered item. ``changed_at`` is what the
    provider reports, not when we read it: an item re-read because it sat on a
    page boundary keeps the timestamp the provider gave it.
    """

    external_id: str
    title: str
    text: str
    url: str
    changed_at: datetime

    def __post_init__(self) -> None:
        for name in ("external_id", "title", "text", "url"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise TypeError(f"SourceItem.{name} must be a string")
            if name != "text" and not value.strip():
                raise ValueError(f"SourceItem.{name} must not be empty")
        if not isinstance(self.changed_at, datetime):
            raise TypeError("SourceItem.changed_at must be a datetime")
        if self.changed_at.tzinfo is None or self.changed_at.utcoffset() is None:
            raise ValueError("SourceItem.changed_at must be timezone-aware")

    def as_dict(self) -> dict[str, Any]:
        return {
            "external_id": self.external_id,
            "title": self.title,
            "text": self.text,
            "url": self.url,
            "changed_at": self.changed_at.isoformat(),
        }


def _cursor_value(value: Any) -> bool:
    """Whether one cursor entry is a JSON scalar a checkpoint may hold."""

    if value is None or isinstance(value, (str, bool, int)):
        return True
    if isinstance(value, float):
        return not (math.isnan(value) or math.isinf(value))
    return False


@dataclass(frozen=True)
class PullPage:
    """One page of provider material plus the checkpoint for the next call.

    ``cursor`` is opaque to callers and JSON-safe: it is stored, reloaded and
    passed back unread. It remains valid after a successful final page, which is
    how the next sync knows where the previous one finished.
    """

    items: tuple[SourceItem, ...]
    cursor: dict[str, Any]
    has_more: bool

    def __post_init__(self) -> None:
        if not isinstance(self.items, tuple):
            raise TypeError("PullPage.items must be a tuple")
        for item in self.items:
            if not isinstance(item, SourceItem):
                raise TypeError("PullPage.items must contain SourceItem values")
        if not isinstance(self.cursor, dict):
            raise TypeError("PullPage.cursor must be a dict")
        for key, value in self.cursor.items():
            if not isinstance(key, str) or not key:
                raise ValueError("PullPage.cursor keys must be non-empty strings")
            if not _cursor_value(value):
                raise ValueError(f"PullPage.cursor[{key!r}] is not a JSON scalar")
        if not isinstance(self.has_more, bool):
            raise TypeError("PullPage.has_more must be a bool")


#: What one provider module exposes to this package's dispatch table.
PROVIDERS_REQUIRED = ("validate_locator", "pull_page")


def coerce_cursor(cursor: Mapping[str, Any] | None) -> dict[str, Any]:
    """A cursor as a fresh dict, refusing a value that is not one.

    A caller with no checkpoint passes ``None`` or ``{}``. Anything else that is
    not a mapping is a programming error, not an empty checkpoint, so it is
    refused rather than silently treated as "read from the beginning" — that
    would re-deliver an entire history without saying so.
    """

    if cursor is None:
        return {}
    if not isinstance(cursor, Mapping):
        raise ProviderError("cursor_invalid", "The reading checkpoint is not a mapping.")
    return dict(cursor)


__all__ = [
    "ERROR_CODES",
    "PROVIDERS_REQUIRED",
    "ProviderError",
    "PullPage",
    "SourceItem",
    "coerce_cursor",
    "redact",
]
