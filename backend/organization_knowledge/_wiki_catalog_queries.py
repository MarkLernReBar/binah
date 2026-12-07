"""Exact-ID scalar lookups shared by catalog authority and metadata queries."""

from __future__ import annotations

from typing import TypeVar

from django.db.models import Model, OuterRef, QuerySet, Subquery

from tenancy.connection_manager import current_tenant_db_alias

from .models import (
    AcceptedKnowledgeRevision,
    KnowledgeCandidate,
    KnowledgeObject,
    KnowledgeRevision,
)
from .services import KnowledgeRequestContext

M = TypeVar("M", bound=Model)


def scoped(model: type[M], context: KnowledgeRequestContext) -> QuerySet[M]:
    return model.objects.using(current_tenant_db_alias()).filter(
        organization_id=context.organization_id
    )


def point_value(rows: QuerySet[M], field: str) -> Subquery:
    return Subquery(rows.order_by().values(field)[:1])


def claim_lineage(context: KnowledgeRequestContext) -> QuerySet[AcceptedKnowledgeRevision]:
    candidate = scoped(KnowledgeCandidate, context).filter(id=OuterRef("candidate_id"))
    revision = scoped(KnowledgeRevision, context).filter(id=OuterRef("_source_revision"))
    source = scoped(KnowledgeObject, context).filter(id=OuterRef("_source_object"))
    return scoped(AcceptedKnowledgeRevision, context).alias(
        _source_revision=point_value(candidate, "source_revision_id"),
        _compiler=point_value(candidate, "compiler_key"),
        _derivation=point_value(candidate, "derivation"),
        _source_object=point_value(revision, "knowledge_object_id"),
        _source_current=point_value(source, "current_revision_id"),
        _retention=point_value(source, "retention_until"),
        _source_ref=point_value(source, "source_ref"),
    )
