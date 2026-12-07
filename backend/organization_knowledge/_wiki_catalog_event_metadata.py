"""Recorded event metadata after current authority verification."""

from __future__ import annotations

from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Substr

from . import wiki_catalog_contracts as wire
from ._wiki_catalog_documents import document_root
from ._wiki_catalog_sources import Budget, Selector, article_rows, identity_rows, json_kind, scoped
from .models import AcceptedKnowledgeRevision, BrainPageRevision, KnowledgeRevision
from .services import KnowledgeNotFound, KnowledgeRequestContext
from .wiki_catalog_contracts import _CatalogEvent as Event


def recorded_event_title(
    context: KnowledgeRequestContext, event: Event, budget: Budget
) -> str | None:
    reference = event.revision
    if isinstance(reference, wire.AcceptedClaim):
        names: tuple[str, ...] = ("name", "title")
        rows = scoped(AcceptedKnowledgeRevision, context).filter(id=reference.revision_id)
    elif isinstance(reference, wire.ArticleRevision):
        names = ("title",)
        rows = scoped(KnowledgeRevision, context).filter(
            id=event.id,
            revision_number=reference.revision_number,
            knowledge_object__source_ref=event.page_key[8:],
            knowledge_object__organization_id=context.organization_id,
        )
    else:
        if isinstance(reference, wire.NativeRevision):
            title = (
                scoped(BrainPageRevision, context)
                .filter(
                    id=reference.revision_id, page_id=reference.page_id, version=reference.version
                )
                .values_list("title", flat=True)
                .first()
            )
            if title is None:
                raise KnowledgeNotFound("Page unavailable")
        elif isinstance(reference, wire.DocumentRevision):
            title = document_root(
                context, Selector(page_key=event.page_key, revision=reference), selected=True
            ).title
            budget.text_bytes -= 1020
            return title if title.strip() else None
        else:
            raise KnowledgeNotFound("Page unavailable")
        budget.text_bytes -= len(title.encode("utf-8"))
        return title if title.strip() else None
    row = (
        rows.annotate(
            **{
                f"label_{name}": Substr(KeyTextTransform(name, "payload"), 1, 255) for name in names
            },
            **{f"kind_{name}": json_kind(KeyTransform(name, "payload")) for name in names},
        )
        .values(*(f"{prefix}_{name}" for name in names for prefix in ("label", "kind")))
        .first()
    )
    if row is None:
        raise KnowledgeNotFound("Page unavailable")
    budget.text_bytes -= sum(
        len(row[f"label_{name}"].encode("utf-8"))
        for name in names
        if isinstance(row[f"label_{name}"], str)
    )
    return next(
        (
            row[f"label_{name}"]
            for name in names
            if row[f"kind_{name}"] == "string"
            and isinstance(row[f"label_{name}"], str)
            and row[f"label_{name}"].strip()
        ),
        None,
    )


def event_is_current(context: KnowledgeRequestContext, event: Event) -> bool:
    reference = event.revision
    if isinstance(reference, wire.AcceptedClaim):
        return identity_rows(context).filter(id=reference.revision_id).exists()
    if isinstance(reference, wire.ArticleRevision):
        return (
            article_rows(context)
            .filter(
                knowledge_object__source_ref=event.page_key[8:],
                revision_number=reference.revision_number,
            )
            .exists()
        )
    if isinstance(reference, wire.DocumentRevision):
        try:
            return (
                document_root(context, Selector(page_key=event.page_key)).revision
                == reference.revision
            )
        except KnowledgeNotFound:
            return False
    return event.is_current
