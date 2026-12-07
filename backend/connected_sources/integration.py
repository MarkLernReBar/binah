"""The single seam between this app and the provider adapters.

The adapters are a SIBLING delivery behind one module path —
``connected_sources.providers`` — exporting:

    validate_locator(provider: str, locator: str) -> str
    SourceItem(external_id, title, text, url, changed_at)
    PullPage(items, cursor, has_more)
    pull_page(provider, locator, token, cursor) -> PullPage
    ProviderError(code)  # with a safe ``.code``

This module deliberately does NOT vendor, stub, or re-declare any of it. It
imports the module at CALL time (so a deployment that ships it simply works, and
so tests can substitute a fake module without editing the package), and it treats
everything crossing the seam as untrusted input: an adapter's page is validated
and normalized before a single byte reaches review.

The three guarantees this seam provides:

* **Bounded.** A page larger than :data:`MAX_ITEMS_PER_PAGE` is refused
  (``page_too_large``) rather than silently truncated — truncation would drop
  material and no one would ever see it.
* **Normalized.** Items become :class:`SourceMaterial` with exactly the fields
  review needs, or are counted as invalid and excluded (reported by the caller).
* **Safe on failure.** An adapter's ``ProviderError`` becomes
  :class:`~connected_sources.errors.SourceProviderError` carrying its code only.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Sequence
from urllib.parse import urlsplit

from .errors import (
    SourceProviderError,
    SourceProviderUnavailable,
    SourceValidationError,
)

#: The adapters' module path. One string, so a deployment or a test can point at
#: exactly one module and nothing else in this package changes.
PROVIDER_MODULE = "connected_sources.providers"

#: Fields the seam requires of the adapter module.
REQUIRED_ADAPTER_EXPORTS: tuple[str, ...] = (
    "validate_locator",
    "pull_page",
    "ProviderError",
)

#: A page may carry at most this many items. Above it the page is REFUSED.
MAX_ITEMS_PER_PAGE = 200

#: Bound on a stored external id / URL, matching the receipt columns.
MAX_EXTERNAL_ID_CHARS = 512
MAX_URL_CHARS = 1000
MAX_TITLE_CHARS = 255


@dataclass(frozen=True, slots=True)
class SourceMaterial:
    """One item, normalized, with everything provenance needs."""

    external_id: str
    title: str
    text: str
    url: str
    changed_at: datetime


@dataclass(frozen=True, slots=True)
class BoundedPage:
    """One validated provider page; ``invalid_count`` items were excluded."""

    items: tuple[SourceMaterial, ...]
    cursor: dict[str, Any]
    has_more: bool
    invalid_count: int = 0


def adapter_module() -> Any:
    """The provider adapter module, or :class:`SourceProviderUnavailable`."""

    try:
        module = importlib.import_module(PROVIDER_MODULE)
    except ImportError as exc:
        raise SourceProviderUnavailable(
            "the provider adapters are not installed in this build"
        ) from exc
    missing = [name for name in REQUIRED_ADAPTER_EXPORTS if not hasattr(module, name)]
    if missing:
        raise SourceProviderUnavailable(
            "the provider adapters are incomplete: missing " + ", ".join(missing)
        )
    return module


def normalize_locator(provider: object, locator: object) -> tuple[str, str]:
    """Validate one provider/locator pair and return it normalized.

    The adapter owns what a locator means (a channel id, a pipeline id, an
    ``owner/repo``); this function only refuses a pair the app cannot store.
    """

    provider_key = str(provider or "").strip().lower()
    if not provider_key:
        raise SourceValidationError("a provider is required")
    if len(provider_key) > 32:
        raise SourceValidationError("provider must be 32 characters or fewer")
    raw_locator = str(locator or "").strip()
    if not raw_locator:
        raise SourceValidationError("a locator is required")
    if len(raw_locator) > 500:
        raise SourceValidationError("locator must be 500 characters or fewer")

    module = adapter_module()
    try:
        normalized = module.validate_locator(provider_key, raw_locator)
    except module.ProviderError as exc:  # type: ignore[misc]
        raise SourceValidationError(
            f"that locator is not valid for {provider_key} "
            f"({getattr(exc, 'code', '') or 'invalid_locator'})"
        ) from exc
    except (TypeError, ValueError) as exc:
        raise SourceValidationError(
            f"that locator is not valid for {provider_key}"
        ) from exc
    text = str(normalized or "").strip()
    if not text:
        raise SourceValidationError(
            f"the {provider_key} adapter did not return a normalized locator"
        )
    if len(text) > 500:
        raise SourceValidationError("the normalized locator is too long to store")
    return provider_key, text


def pull_page(
    provider: str,
    locator: str,
    token: str,
    cursor: dict[str, Any],
) -> BoundedPage:
    """Call the adapter once and validate everything it returned."""

    module = adapter_module()
    try:
        page = module.pull_page(provider, locator, token, dict(cursor or {}))
    except module.ProviderError as exc:  # type: ignore[misc]
        raise SourceProviderError(getattr(exc, "code", "")) from exc

    items = _as_sequence(getattr(page, "items", None))
    if items is None:
        raise SourceProviderError("malformed_page")
    if len(items) > MAX_ITEMS_PER_PAGE:
        # Refused, never truncated: a silently shortened page is material nobody
        # will ever see, and the run would still report success.
        raise SourceProviderError("page_too_large")

    next_cursor = getattr(page, "cursor", None)
    if not isinstance(next_cursor, dict):
        raise SourceProviderError("malformed_cursor")
    has_more = getattr(page, "has_more", None)
    if not isinstance(has_more, bool):
        raise SourceProviderError("malformed_page")

    normalized: list[SourceMaterial] = []
    invalid = 0
    for raw in items:
        material = _normalize_item(raw)
        if material is None:
            invalid += 1
            continue
        normalized.append(material)
    return BoundedPage(
        items=tuple(normalized),
        cursor=dict(next_cursor),
        has_more=has_more,
        invalid_count=invalid,
    )


def _as_sequence(value: object) -> Sequence[Any] | None:
    if value is None or isinstance(value, (str, bytes, dict)):
        return None
    if isinstance(value, Sequence):
        return value
    if isinstance(value, Iterable):
        return tuple(value)
    return None


def _normalize_item(raw: object) -> SourceMaterial | None:
    """One adapter item as :class:`SourceMaterial`, or ``None`` when unusable."""

    external_id = str(getattr(raw, "external_id", "") or "").strip()
    if not external_id or len(external_id) > MAX_EXTERNAL_ID_CHARS:
        return None
    title = str(getattr(raw, "title", "") or "").strip()
    text = str(getattr(raw, "text", "") or "").strip()
    if not title and not text:
        return None
    url = str(getattr(raw, "url", "") or "").strip()
    if len(url) > MAX_URL_CHARS or not _is_absolute_http_url(url):
        return None
    changed_at = getattr(raw, "changed_at", None)
    if not isinstance(changed_at, datetime):
        return None
    if changed_at.tzinfo is None or changed_at.utcoffset() is None:
        # Provenance carries an instant; a naive value is not one.
        return None
    return SourceMaterial(
        external_id=external_id,
        title=(title or external_id)[:MAX_TITLE_CHARS],
        text=text,
        url=url,
        changed_at=changed_at,
    )


def _is_absolute_http_url(value: str) -> bool:
    if not value:
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return parts.scheme in {"http", "https"} and bool(parts.netloc)


__all__ = [
    "MAX_ITEMS_PER_PAGE",
    "PROVIDER_MODULE",
    "REQUIRED_ADAPTER_EXPORTS",
    "BoundedPage",
    "SourceMaterial",
    "adapter_module",
    "normalize_locator",
    "pull_page",
]
