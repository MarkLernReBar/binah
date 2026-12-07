"""Turn one source item into the payload the governed review door accepts.

Three properties matter here, and all three are chosen rather than inferred:

**Identity is the CONNECTION's, not the provider's.** The claim ``source_ref``
carries the connection id first, then the provider, then the provider's own item
id. Two connections of the same provider can legitimately hold the same external
id — two HubSpot portals both have deal ``987``, two Slack workspaces both have
``C0123:1767609900.000200`` — and a reference keyed on provider + external id
alone made them the same object: a new page from one connection could supersede
the accepted page of the other. The connection id is a durable identity this
product already owns; nothing here reaches for an upstream account id that the
provider may not publish. An over-long identity is hashed, deterministically, so
the reference stays inside the claim column's bound.

**Deterministic by default.** This module makes NO model call on its own. A busy
feed must not become an implicit per-item paid bulk job, so an unopted source is
classified by a fixed table plus a small closed keyword rule, and
:mod:`connected_sources.model_assist` is only consulted when the connection has
explicitly opted in.

**Provenance is inside the material.** Every proposal carries the item's stable
reference and the canonical page URL in the body, so a reviewer reading the page
sees where it came from and a later change to the same external id can be matched
back to it.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from organization_knowledge.brain_suggest import CATEGORY_VALUES

from .integration import SourceMaterial

#: Review keeps one chunk per proposal; 20,000 is the ingest boundary, so the
#: material is capped just below it (provenance is appended after the text) and a
#: truncation notice is written when anything was dropped.
MAX_MATERIAL_CHARS = 19_400

#: Field bounds the review door enforces. Kept here so a long item is truncated
#: deliberately instead of being refused halfway through a run.
MAX_TITLE_CHARS = 255
MAX_STATEMENT_CHARS = 8_000
MAX_SOURCE_REF_CHARS = 512

#: The prefix every reference this app writes starts with.
SOURCE_REF_PREFIX = "connected-source"


@dataclass(frozen=True, slots=True)
class SignalShape:
    """The classification for one provider's items."""

    signal_kind: str
    page_type: str
    category: str
    folder: str


#: Provider -> classification. Each provider's material is a different kind of
#: knowledge, and naming that here is what makes the review queue readable.
_SHAPES: dict[str, SignalShape] = {
    # A public channel is where decisions and rationale get discussed.
    "slack": SignalShape(
        signal_kind="slack_thread",
        page_type="decision",
        category="company",
        folder="company",
    ),
    # A pipeline's items are deal outcomes, which are customer evidence. The page
    # type must be one the Brain catalog declares (``business_pages.PAGE_CATALOG``):
    # a type outside it is refused by the review door, so "account" — which the
    # catalog does not have — would have made every HubSpot proposal a rejection.
    "hubspot": SignalShape(
        signal_kind="crm_outcome",
        page_type="customer-proof",
        category="customers-and-icp",
        folder="customers-and-icp",
    ),
    # A repository's material is product documentation.
    "github": SignalShape(
        signal_kind="chunked_document",
        page_type="product",
        category="products",
        folder="products",
    ),
}

_FALLBACK = SignalShape(
    signal_kind="chunked_document",
    page_type="company-description",
    category="company",
    folder="company",
)

#: Fact sub-kinds the door already understands (see
#: ``brain_external_ingest._SUBKIND_PAGE_TYPE``). Only a closed keyword rule may
#: select one; an unmatched item keeps the provider's default shape.
_WON_MARKERS = ("closed won", "closed-won", "won deal", "deal won")
_LOST_MARKERS = ("closed lost", "closed-lost", "lost deal", "deal lost")


def shape_for(provider: str) -> SignalShape:
    """The classification for ``provider``; the workspace-safe default otherwise."""

    return _SHAPES.get(str(provider or "").strip().lower(), _FALLBACK)


def subkind_for(provider: str, text: str) -> str:
    """A closed-vocabulary fact sub-kind, or ``""`` when the text says nothing."""

    if str(provider or "").strip().lower() != "hubspot":
        return ""
    lowered = f" {str(text or '').lower()} "
    if any(marker in lowered for marker in _WON_MARKERS):
        return "closed_won"
    if any(marker in lowered for marker in _LOST_MARKERS):
        return "closed_lost"
    return ""


def source_ref_base(
    connection_id: object, provider: str, external_id: str
) -> str:
    """The stable provenance prefix for one item OF ONE CONNECTION.

    ``connected-source:<connection uuid>:<provider>:<external id>``. The
    connection comes first because it is the identity that actually disambiguates
    two portals, two workspaces or two repositories that reuse a provider id, and
    an accepted page can only be superseded by a newer version of the same
    connection's same item.

    An identity longer than the claim column's bound is replaced by a stable hash
    of the WHOLE identity (connection, provider and item id), so a long item id
    cannot collapse onto another item's reference and cannot be truncated into an
    identifier that happens to match a different record.
    """

    provider_key = str(provider or "").strip().lower()
    item_id = str(external_id or "").strip()
    connection_key = str(connection_id or "").strip().lower()
    if not connection_key:
        raise ValueError("a source reference needs the connection it belongs to")
    identity = f"{connection_key}\x1f{provider_key}\x1f{item_id}"
    base = f"{SOURCE_REF_PREFIX}:{connection_key}:{provider_key}:{item_id}"
    if len(base) <= MAX_SOURCE_REF_CHARS - 20:
        return base
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return f"{SOURCE_REF_PREFIX}:{connection_key}:{provider_key}:{digest[:40]}"


def source_ref_for(
    connection_id: object, provider: str, external_id: str, content_hash: str
) -> str:
    """The provenance reference for ONE CONTENT VERSION of an item.

    The content hash is part of the reference because review's duplicate check is
    per ``source_ref``: a changed item must be a new reference or it would be
    mistaken for the version already queued. Repeated pulls of identical content
    therefore collapse, and changed content does not.
    """

    base = source_ref_base(connection_id, provider, external_id)
    versioned = f"{base}:{str(content_hash or '')[:16]}"
    return versioned[:MAX_SOURCE_REF_CHARS]


def grounded_statement(text: str, candidate: str) -> str:
    """``candidate`` when it is literally in ``text``, else ``""``.

    A model may propose a statement; only a sentence the source actually contains
    may become the claim. Whitespace is normalised on both sides before the
    comparison, and nothing is paraphrased here: an ungrounded candidate is
    dropped and the deterministic sentence is used instead.
    """

    haystack = " ".join(str(text or "").split())
    needle = " ".join(str(candidate or "").split())
    if not needle or not haystack:
        return ""
    return needle if needle in haystack else ""


def build_signal_payload(
    *,
    connection_id: object,
    provider: str,
    label: str,
    material: SourceMaterial,
    source_ref: str,
    supersedes_claim_id: str | None = None,
    truncated: bool = False,
    suggestion: Any = None,
) -> dict[str, Any]:
    """The payload :func:`brain_external_ingest.ingest_external_signal` accepts.

    ``suggestion`` is a :class:`connected_sources.model_assist.Classification`
    when the connection opted into model assistance. Its statement is used only
    if it is grounded in the item's own text; its category must be one the review
    door already understands, or the deterministic one is kept.
    """

    shape = shape_for(provider)
    text = str(material.text or "").strip()
    title = str(material.title or "").strip() or material.external_id
    if not text:
        text = title
    if len(text) > MAX_MATERIAL_CHARS:
        text = text[:MAX_MATERIAL_CHARS]
        truncated = True

    category = shape.category
    folder = shape.folder
    statement = text[:MAX_STATEMENT_CHARS]
    if suggestion is not None:
        candidate = grounded_statement(text, getattr(suggestion, "statement", ""))
        if candidate:
            statement = candidate[:MAX_STATEMENT_CHARS]
        suggested_category = str(getattr(suggestion, "category", "") or "")
        suggested_folder = str(getattr(suggestion, "folder", "") or "")
        if suggested_category in CATEGORY_VALUES:
            category = suggested_category
            if suggested_folder and suggested_folder != suggested_category:
                folder = suggested_folder
            else:
                folder = suggested_category
        suggested_title = str(getattr(suggestion, "title", "") or "").strip()
        if suggested_title:
            title = suggested_title

    provenance_lines = [
        "",
        "---",
        f"Source: {material.url}",
        f"Provider: {shape.signal_kind.split('_')[0]} / {str(provider or '').strip().lower()}",
        f"Connection: {str(connection_id or '').strip().lower()}",
    ]
    label_text = str(label or "").strip()
    if label_text:
        provenance_lines.append(f"Source label: {label_text}")
    provenance_lines.append(f"External id: {material.external_id}")
    engine = str(getattr(suggestion, "engine", "") or "") if suggestion is not None else ""
    if engine:
        provenance_lines.append(f"Classification: {engine}")
    if truncated:
        provenance_lines.append(
            f"Truncated: kept the first {MAX_MATERIAL_CHARS:,} characters of this item."
        )
    body = f"{text}\n" + "\n".join(provenance_lines)
    payload: dict[str, Any] = {
        "signal_kind": shape.signal_kind,
        "source_ref": source_ref,
        "title": title[:MAX_TITLE_CHARS],
        "statement": statement[:MAX_STATEMENT_CHARS],
        "body": body[:400_000],
        "page_type": shape.page_type,
        "category": category,
        "folder": folder,
        "visibility": "org",
    }
    subkind = subkind_for(provider, text)
    if subkind:
        payload["subkind"] = subkind
    if supersedes_claim_id:
        payload["supersedes_claim_id"] = str(supersedes_claim_id)
    if payload["category"] not in CATEGORY_VALUES:
        # Cannot happen with the table above, and if it ever does the review door
        # would refuse the item; fail here, where the reason is visible.
        raise AssertionError(f"unknown knowledge category {payload['category']!r}")
    return payload


__all__ = [
    "MAX_MATERIAL_CHARS",
    "MAX_SOURCE_REF_CHARS",
    "MAX_STATEMENT_CHARS",
    "MAX_TITLE_CHARS",
    "SOURCE_REF_PREFIX",
    "SignalShape",
    "build_signal_payload",
    "grounded_statement",
    "shape_for",
    "source_ref_base",
    "source_ref_for",
    "subkind_for",
]
