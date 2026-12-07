"""Versioned page locators and immutable private identity checkpoints.

Locators only recover semantic TEXT. Existing verifiers remain the authority.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal

from django.core import signing
from django.utils import timezone
from pydantic import JsonValue

if TYPE_CHECKING:
    from .services import KnowledgeRequestContext

IdentityFormat = Literal["literal.v1", "reference.v1"]
REFERENCE_PREFIX = "entity-ref:v1:"
CHECKPOINT_PREFIX = "entity-anchor:v1:"
REFERENCE_RE = re.compile(
    r"entity-ref:v1:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z"
)
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


@dataclass
class Protocol:
    context: KnowledgeRequestContext
    identity_format: IdentityFormat
    deadline: datetime


_protocol: ContextVar[Protocol | None] = ContextVar("catalog_identity_protocol", default=None)


def identity_format() -> IdentityFormat:
    current = _protocol.get()
    return current.identity_format if current else "literal.v1"


def catalog_version() -> Literal["company_brain_catalog.v1", "company_brain_catalog.v2"]:
    return (
        "company_brain_catalog.v2"
        if identity_format() == "reference.v1"
        else "company_brain_catalog.v1"
    )


def read_version() -> Literal["company_brain_read.v1", "company_brain_read.v2"]:
    return (
        "company_brain_read.v2" if identity_format() == "reference.v1" else "company_brain_read.v1"
    )


def chain_deadline() -> datetime:
    current = _protocol.get()
    return current.deadline if current else timezone.now() + timedelta(seconds=900)


def retain_deadline(deadline: datetime) -> None:
    current = _protocol.get()
    if current:
        current.deadline = min(current.deadline, deadline)
    if timezone.now() >= deadline:
        from ._wiki_catalog_sources import CatalogChanged

        raise CatalogChanged("Read chain expired; refresh the read")


def _metadata(context: KnowledgeRequestContext, token: str) -> dict[str, JsonValue]:
    from ._wiki_catalog_sources import TOKEN_SALT, TOKEN_TTL, scoped
    from .models import KnowledgeAccessReceipt
    from .services import KnowledgeNotFound

    try:
        receipt_id = uuid.UUID(signing.loads(token, salt=TOKEN_SALT, max_age=TOKEN_TTL))
    except (signing.BadSignature, TypeError, ValueError) as exc:
        raise KnowledgeNotFound("Page unavailable") from exc
    value = (
        scoped(KnowledgeAccessReceipt, context)
        .filter(id=receipt_id, actor_id=context.actor_id, operation="wiki_catalog")
        .values_list("metadata", flat=True)
        .first()
    )
    if not isinstance(value, dict):
        raise KnowledgeNotFound("Page unavailable")
    return value


@contextmanager
def identity_scope(
    context: KnowledgeRequestContext,
    requested: IdentityFormat | None,
    *,
    selectors: Sequence[str] = (),
    token: str | None = None,
) -> Iterator[None]:
    from .services import KnowledgeServiceError

    modes: set[str] = set()
    if any(value.lower().startswith("entity-ref:") for value in selectors):
        modes.add("reference.v1")
    if token:
        modes.add(str(_metadata(context, token).get("identity_format", "literal.v1")))
    if requested is not None:
        modes.add(requested)
    if len(modes) > 1 or modes - {"literal.v1", "reference.v1"}:
        raise KnowledgeServiceError("Conflicting catalog identity formats")
    mode: IdentityFormat = "reference.v1" if "reference.v1" in modes else "literal.v1"
    marker = _protocol.set(Protocol(context, mode, timezone.now() + timedelta(seconds=900)))
    try:
        yield
    finally:
        _protocol.reset(marker)


def reference_id(value: str) -> uuid.UUID:
    from .services import KnowledgeServiceError

    if not REFERENCE_RE.fullmatch(value):
        raise KnowledgeServiceError("Invalid entity page address")
    return uuid.UUID(value[len(REFERENCE_PREFIX) :])


def _keys(context: KnowledgeRequestContext):
    from ._wiki_catalog_queries import scoped
    from .models import AcceptedKnowledgeIdentityKey

    return scoped(AcceptedKnowledgeIdentityKey, context)


def semantic_key(context: KnowledgeRequestContext, value: str) -> str:
    from .services import KnowledgeNotFound, KnowledgeServiceError

    if not value.lower().startswith("entity-ref:"):
        if value.lower().startswith("entity-anchor:"):
            raise KnowledgeServiceError("Private identity is not a page address")
        return value
    anchor = reference_id(value)
    if identity_format() != "reference.v1":
        raise KnowledgeServiceError("Unexpected entity page address")
    key = _keys(context).filter(revision_id=anchor).values_list("identity_key", flat=True).first()
    if key is None:
        raise KnowledgeNotFound("Page unavailable")
    return key


def public_key(key: str, anchor: uuid.UUID | None = None) -> str:
    """A verified caller supplies its current root, never an event's evidence UUID."""
    if identity_format() != "reference.v1" or not key.startswith("entity:"):
        return key
    if anchor is None:
        raise ValueError("A public accepted address requires a verified current root")
    return REFERENCE_PREFIX + str(anchor)


def checkpoint_key(value: str, *, restore: bool) -> str:
    from .services import KnowledgeNotFound

    current = _protocol.get()
    if current is None:
        raise RuntimeError("Identity checkpoint requires the catalog read scope")
    if restore:
        if not value.startswith(CHECKPOINT_PREFIX):
            return value
        try:
            anchor = uuid.UUID(value[len(CHECKPOINT_PREFIX) :])
        except ValueError as exc:
            raise KnowledgeNotFound("Page unavailable") from exc
        key = (
            _keys(current.context)
            .filter(revision_id=anchor)
            .values_list("identity_key", flat=True)
            .first()
        )
        if key is None:
            raise KnowledgeNotFound("Page unavailable")
        return key
    if not value.startswith("entity:"):
        return value
    anchor = (
        _keys(current.context)
        .filter(identity_key=value)
        .order_by("revision_id")
        .values_list("revision_id", flat=True)
        .first()
    )
    if anchor is None:
        raise KnowledgeNotFound("Page unavailable")
    return CHECKPOINT_PREFIX + str(anchor)


def checkpoint_state(value: dict[str, JsonValue], *, restore: bool) -> dict[str, JsonValue]:
    """Visit declared private semantic slots only; body/payload strings never enter here."""

    def key(row: dict[str, JsonValue], name: str) -> None:
        item = row.get(name)
        if isinstance(item, str) and item:
            row[name] = checkpoint_key(item, restore=restore)

    def selector(row: JsonValue) -> None:
        if isinstance(row, dict):
            key(row, "page_key")

    def verified(row: JsonValue) -> None:
        if isinstance(row, dict):
            key(row, "page_key")
            selector(row.get("selector"))
            key(row, "alias_from")

    def reader(row: JsonValue) -> None:
        if isinstance(row, dict):
            selector(row.get("selector"))
            verified(row.get("verified"))
            page = row.get("verified")
            if isinstance(page, dict) and page.get("authority") == "derived_view":
                key(row, "after")
            verification = row.get("verification")
            if isinstance(verification, dict):
                selector(verification.get("selector"))
            key(row, "alias_from")

    def progress(row: JsonValue) -> None:
        if isinstance(row, dict):
            if row.get("phase") == 0:
                key(row, "after")
            for name in ("key", "match_field", "match_id"):
                key(row, name)
            reader(row.get("reader"))

    for name in ("progress", "facet_progress", "origin"):
        progress(value.get(name))
    for name in ("reader", "origin_reader", "verification"):
        reader(value.get(name))
    verified(value.get("page"))
    active = value.get("active")
    if isinstance(active, dict):
        key(active, "page_key")
    heads = value.get("heads")
    if isinstance(heads, list):
        for head in heads:
            if isinstance(head, dict):
                key(head, "page_key")
    mention = value.get("mention")
    if isinstance(mention, dict):
        reader(mention.get("target"))
    nodes = value.get("nodes")
    if isinstance(nodes, list):
        for node in nodes:
            if isinstance(node, list) and len(node) == 2 and isinstance(node[0], str):
                node[0] = checkpoint_key(node[0], restore=restore)
    return value
