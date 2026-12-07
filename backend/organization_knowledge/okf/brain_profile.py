"""``okf-brain-pages.v1``: the OKF document shape that lands as Company Brain pages.

The candidate profile (``profile.py``) maps a document onto one claim whose
sources are accepted revisions already in the tenant. A Company Brain drop is
different: each document *is* a page (``BrainPage``), its claims carry their own
citations, and its sources are v2 files or approved public pages that become
``source`` pages. This module is the pure, bounded validation of that shape; it
reads the same bundle format and uses the same bounded YAML loader and typed
errors as the candidate lane, and writes nothing.

Frontmatter keys (everything else is refused: a page cannot carry unknown
fields, because nothing preserves them):

``okf_version`` ("0.2"), ``title``, ``type`` (a ``BRAIN_PAGE_TYPES`` key),
``slug``, ``as_of`` (ISO date or datetime), ``v2_status`` (``accepted`` or
``proposed``: what the v2 record said, never what this lane decides), ``sources``
(1+ of ``{ref, page}``), ``claims`` (``{text, source_ref, observed_at,
confidence?, v2_status}``), ``values`` (fact pages only: ``{version, value,
as_of, rationale?}``), ``links`` (``{target, anchor}``) and the optional source
lifecycle keys ``source_ref`` (default the slug), ``source_version`` (default the
content hash) and ``operation`` (``upsert`` or ``remove``; a ``remove`` document
needs no ``sources`` and retires the page).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Mapping

from ..models import BRAIN_PAGE_TYPE_KEYS, BrainClaim
from .profile import (
    OKF_PROFILE_VERSION,
    OkfBoundExceeded,
    OkfMalformedDocument,
    OkfVersionError,
    normalize_okf_version,
)

BRAIN_PROFILE_KEY = "okf-brain-pages.v1"
#: Document operations the page lane understands. ``upsert`` admits or updates a
#: page; ``remove`` records a removal disposition and retires the page, so a
#: source that vanishes from a drop is retired instead of surviving as knowledge.
BRAIN_PROFILE_OPERATION_UPSERT = "upsert"
BRAIN_PROFILE_OPERATION_REMOVE = "remove"
BRAIN_PROFILE_OPERATIONS = (
    BRAIN_PROFILE_OPERATION_UPSERT,
    BRAIN_PROFILE_OPERATION_REMOVE,
)
MAX_BRAIN_SOURCE_REF = 512
MAX_BRAIN_SOURCE_VERSION = 128
BRAIN_PROFILE_KEYS = frozenset(
    {
        "okf_version",
        "title",
        "type",
        "slug",
        "as_of",
        "v2_status",
        "sources",
        "claims",
        "values",
        "links",
        "source_ref",
        "source_version",
        "operation",
    }
)
V2_STATUSES = ("accepted", "proposed")
MAX_BRAIN_CLAIMS = 150
MAX_BRAIN_LINKS = 100
MAX_BRAIN_VALUES = 50
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,199}$")
_CONFIDENCE = frozenset(value for value, _label in BrainClaim.Confidence.choices)


@dataclass(frozen=True)
class BrainSourceRef:
    ref: str
    page: str


@dataclass(frozen=True)
class BrainClaimInput:
    text: str
    source_ref: str
    observed_at: datetime
    confidence: str
    v2_status: str


@dataclass(frozen=True)
class BrainValueInput:
    version: int
    value: str
    as_of: datetime
    rationale: str


@dataclass(frozen=True)
class BrainLinkInput:
    target: str
    anchor: str


@dataclass(frozen=True)
class BrainPageDocument:
    bundle_path: str
    content_hash: str
    page_type: str
    title: str
    slug: str
    body: str
    as_of: datetime
    v2_status: str
    sources: tuple[BrainSourceRef, ...]
    claims: tuple[BrainClaimInput, ...]
    values: tuple[BrainValueInput, ...]
    links: tuple[BrainLinkInput, ...]
    #: Durable identity of the source document (defaults to the page slug).
    source_ref: str
    #: Monotonic source version (defaults to the document content hash).
    source_version: str
    #: ``upsert`` admits/updates; ``remove`` retires the page.
    operation: str


def _text(value: Any, *, path: str, bundle_path: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise OkfMalformedDocument(f"{bundle_path}: {path} must be a non-empty string")
    if len(value) > limit:
        raise OkfBoundExceeded(f"{bundle_path}: {path} exceeds {limit} characters")
    return value.strip()


def _slug(value: Any, *, path: str, bundle_path: str) -> str:
    slug = _text(value, path=path, bundle_path=bundle_path, limit=200)
    if not _SLUG.fullmatch(slug):
        raise OkfMalformedDocument(
            f"{bundle_path}: {path} must be lowercase letters, digits and hyphens"
        )
    return slug


def _moment(value: Any, *, path: str, bundle_path: str) -> datetime:
    """ISO-8601 date or datetime; a bare date reads as UTC midnight, never 'now'."""

    raw = _text(value, path=path, bundle_path=bundle_path, limit=64)
    try:
        parsed = (
            datetime.fromisoformat(raw)
            if "T" in raw or " " in raw
            else datetime.combine(date.fromisoformat(raw), datetime.min.time())
        )
    except ValueError as exc:
        raise OkfMalformedDocument(f"{bundle_path}: {path} is not ISO-8601: {raw!r}") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _status(value: Any, *, path: str, bundle_path: str) -> str:
    if value not in V2_STATUSES:
        raise OkfMalformedDocument(
            f"{bundle_path}: {path} must be one of {', '.join(V2_STATUSES)}"
        )
    return value


def _mapping_list(value: Any, *, path: str, bundle_path: str, limit: int, required=False):
    if value is None and not required:
        return []
    if not isinstance(value, list) or (required and not value):
        raise OkfMalformedDocument(f"{bundle_path}: {path} must be a non-empty list")
    if len(value) > limit:
        raise OkfBoundExceeded(f"{bundle_path}: {path} exceeds the {limit}-item bound")
    for index, item in enumerate(value):
        if not isinstance(item, Mapping):
            raise OkfMalformedDocument(f"{bundle_path}: {path}[{index}] must be a mapping")
    return value


def _closed(item: Mapping, allowed: set[str], *, path: str, bundle_path: str) -> None:
    extra = sorted(set(item) - allowed)
    if extra:
        raise OkfMalformedDocument(
            f"{bundle_path}: {path} has unknown keys {', '.join(extra)}"
        )


def validate_brain_page(
    *,
    bundle_path: str,
    content_hash: str,
    frontmatter: Mapping[str, Any],
    body: str,
) -> BrainPageDocument:
    """Validate one document against ``okf-brain-pages.v1``; refusals are typed."""

    extra = sorted(set(frontmatter) - BRAIN_PROFILE_KEYS)
    if extra:
        raise OkfMalformedDocument(
            f"{bundle_path}: frontmatter has keys outside {BRAIN_PROFILE_KEY}: {', '.join(extra)}"
        )
    if "okf_version" not in frontmatter:
        raise OkfMalformedDocument(f"{bundle_path}: okf_version is required")
    if normalize_okf_version(frontmatter["okf_version"]) != OKF_PROFILE_VERSION:
        raise OkfVersionError(f"{bundle_path}: okf_version must be {OKF_PROFILE_VERSION}")

    page_type = frontmatter.get("type")
    if page_type not in BRAIN_PAGE_TYPE_KEYS:
        raise OkfMalformedDocument(
            f"{bundle_path}: type must be one of {', '.join(sorted(BRAIN_PAGE_TYPE_KEYS))}"
        )
    title = _text(frontmatter.get("title"), path="title", bundle_path=bundle_path, limit=255)
    slug = _slug(frontmatter.get("slug"), path="slug", bundle_path=bundle_path)
    as_of = _moment(frontmatter.get("as_of"), path="as_of", bundle_path=bundle_path)
    operation = frontmatter.get("operation", BRAIN_PROFILE_OPERATION_UPSERT)
    if operation not in BRAIN_PROFILE_OPERATIONS:
        raise OkfMalformedDocument(
            f"{bundle_path}: operation must be one of {', '.join(BRAIN_PROFILE_OPERATIONS)}"
        )
    source_ref = _text(
        frontmatter.get("source_ref", slug),
        path="source_ref",
        bundle_path=bundle_path,
        limit=MAX_BRAIN_SOURCE_REF,
    )
    source_version = str(frontmatter.get("source_version", "") or "").strip()
    if len(source_version) > MAX_BRAIN_SOURCE_VERSION:
        raise OkfBoundExceeded(
            f"{bundle_path}: source_version exceeds {MAX_BRAIN_SOURCE_VERSION} characters"
        )
    if not source_version:
        # The content hash is the deterministic default version, so identical
        # bytes replay and changed bytes under the same source_ref are new.
        source_version = content_hash
    v2_status = _status(frontmatter.get("v2_status", "proposed"), path="v2_status", bundle_path=bundle_path)

    sources = []
    for index, item in enumerate(
        _mapping_list(
            frontmatter.get("sources"),
            path="sources",
            bundle_path=bundle_path,
            limit=50,
            required=operation != BRAIN_PROFILE_OPERATION_REMOVE,
        )
    ):
        _closed(item, {"ref", "page"}, path=f"sources[{index}]", bundle_path=bundle_path)
        sources.append(
            BrainSourceRef(
                ref=_text(item.get("ref"), path=f"sources[{index}].ref", bundle_path=bundle_path, limit=512),
                page=_slug(item.get("page"), path=f"sources[{index}].page", bundle_path=bundle_path),
            )
        )
    refs = [source.ref for source in sources]
    if len(set(refs)) != len(refs):
        raise OkfMalformedDocument(f"{bundle_path}: sources[].ref values must be unique")

    claims = []
    for index, item in enumerate(
        _mapping_list(
            frontmatter.get("claims"), path="claims", bundle_path=bundle_path, limit=MAX_BRAIN_CLAIMS
        )
    ):
        path = f"claims[{index}]"
        _closed(
            item,
            {"text", "source_ref", "observed_at", "confidence", "v2_status"},
            path=path,
            bundle_path=bundle_path,
        )
        claim_source_ref = _text(item.get("source_ref"), path=f"{path}.source_ref", bundle_path=bundle_path, limit=512)
        if claim_source_ref not in refs:
            raise OkfMalformedDocument(
                f"{bundle_path}: {path}.source_ref {claim_source_ref!r} is not one of the document's sources"
            )
        confidence = item.get("confidence", "")
        if confidence not in _CONFIDENCE:
            raise OkfMalformedDocument(f"{bundle_path}: {path}.confidence must be high, medium, low or empty")
        claim_status = _status(item.get("v2_status"), path=f"{path}.v2_status", bundle_path=bundle_path)
        if claim_status == "accepted" and v2_status != "accepted":
            raise OkfMalformedDocument(
                f"{bundle_path}: {path} is v2-accepted but its page is not; a claim cannot be "
                "accepted on a page that is not"
            )
        claims.append(
            BrainClaimInput(
                text=_text(item.get("text"), path=f"{path}.text", bundle_path=bundle_path, limit=8192),
                source_ref=claim_source_ref,
                observed_at=_moment(item.get("observed_at"), path=f"{path}.observed_at", bundle_path=bundle_path),
                confidence=confidence,
                v2_status=claim_status,
            )
        )

    values = []
    for index, item in enumerate(
        _mapping_list(
            frontmatter.get("values"), path="values", bundle_path=bundle_path, limit=MAX_BRAIN_VALUES
        )
    ):
        path = f"values[{index}]"
        _closed(item, {"version", "value", "as_of", "rationale"}, path=path, bundle_path=bundle_path)
        version = item.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise OkfMalformedDocument(f"{bundle_path}: {path}.version must be a positive integer")
        rationale = item.get("rationale", "")
        if not isinstance(rationale, str):
            raise OkfMalformedDocument(f"{bundle_path}: {path}.rationale must be a string")
        values.append(
            BrainValueInput(
                version=version,
                value=_text(item.get("value"), path=f"{path}.value", bundle_path=bundle_path, limit=8192),
                as_of=_moment(item.get("as_of"), path=f"{path}.as_of", bundle_path=bundle_path),
                rationale=rationale.strip(),
            )
        )
    if values and page_type != "fact":
        raise OkfMalformedDocument(f"{bundle_path}: values belong to fact pages only")
    if page_type == "fact" and not values:
        raise OkfMalformedDocument(f"{bundle_path}: a fact page needs at least one value")
    if [value.version for value in values] != sorted({value.version for value in values}):
        raise OkfMalformedDocument(f"{bundle_path}: values[].version must be unique and ascending")

    links = []
    for index, item in enumerate(
        _mapping_list(frontmatter.get("links"), path="links", bundle_path=bundle_path, limit=MAX_BRAIN_LINKS)
    ):
        path = f"links[{index}]"
        _closed(item, {"target", "anchor"}, path=path, bundle_path=bundle_path)
        links.append(
            BrainLinkInput(
                target=_slug(item.get("target"), path=f"{path}.target", bundle_path=bundle_path),
                anchor=_text(item.get("anchor"), path=f"{path}.anchor", bundle_path=bundle_path, limit=255),
            )
        )

    return BrainPageDocument(
        bundle_path=bundle_path,
        content_hash=content_hash,
        page_type=page_type,
        title=title,
        slug=slug,
        body=body.strip("\n"),
        as_of=as_of,
        v2_status=v2_status,
        sources=tuple(sources),
        claims=tuple(claims),
        values=tuple(values),
        links=tuple(links),
        source_ref=source_ref,
        source_version=source_version,
        operation=operation,
    )


__all__ = [
    "BRAIN_PROFILE_KEY",
    "BRAIN_PROFILE_OPERATION_REMOVE",
    "BRAIN_PROFILE_OPERATION_UPSERT",
    "BRAIN_PROFILE_OPERATIONS",
    "BrainClaimInput",
    "BrainLinkInput",
    "BrainPageDocument",
    "BrainSourceRef",
    "BrainValueInput",
    "validate_brain_page",
]
