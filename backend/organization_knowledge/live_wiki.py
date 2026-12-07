"""Live model-visible accepted-knowledge read for the agent filesystem (B04).

The agent's read-only ``/wiki/`` mount renders the governed knowledge wiki for
actual model input. Its page and index reads were sourced from the
nightly-derived :class:`KnowledgeGraphSnapshot` read model
(:mod:`organization_knowledge.wiki`). A subject accepted after the last
snapshot build did not exist in that model until the next nightly build, so
newly accepted knowledge was invisible to the model — and a subject that had
never been admitted to a snapshot could not be read at all — even though the
same accepted rows were live in the consumer gateway.

This module derives the SAME governed page population from the LIVE authorized
accepted projections and governed documents, with the SAME grant rule, the
SAME page builders, the SAME citation rows and the SAME authority labels the
wiki read model already uses. It is deliberately not a second reader: only the
subject population and the existence check are computed live instead of read
from a derived row. The agent filesystem prefers the snapshot path and falls
back here, so the snapshot-complete output stays byte-identical while knowledge
accepted between builds reaches model context immediately.

Correctness boundaries carried by construction:

* **Grants.** ``_eligible_projections`` / ``_granted_projections`` decide
  eligibility live, exactly as every other Organization Knowledge read does. A
  claim the caller's grants do not cover is withheld behind the same
  ``KnowledgeNotFound`` a missing subject raises; the index row is absent too.
* **Corrections.** The page builders read each projection's CURRENT revision
  from the live accepted rows, so a correction is served at the next read with
  no cache or snapshot rebuild and the claim row carries its consumed
  ``revision_id`` for citation binding.
* **Read only.** Every operation is a bounded, org-scoped, receipted read; no
  row changes and no receipt re-emission.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any, Iterable

from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias

from . import wiki as wiki_services
from .graph_snapshot import (
    _admission_plan,
    _display_name,
    _entity_read_view,
    _node_cap_for_organization,
)
from .models import AcceptedKnowledgeRevision, KnowledgeGraphNode
from .services import KnowledgeNotFound, KnowledgeRequestContext

#: Stable namespace for the deterministic synthetic node ids the live index
#: reports. A live node has no durable ``KnowledgeGraphNode`` row, so its id is
#: derived from its subject key: stable across reads (pagination and ordering
#: stay deterministic) and distinct from any real snapshot node id.
LIVE_NODE_NAMESPACE = uuid.UUID("c2f0f8f6-2f2e-4a3c-9c9b-2b7d2e5f5b1a")

_LIVE_KIND_BY_PLAN_KIND = {
    "concept": KnowledgeGraphNode.NodeKind.CONCEPT,
    "entity": KnowledgeGraphNode.NodeKind.ENTITY,
    "cluster": KnowledgeGraphNode.NodeKind.CONCEPT,
    "playbook": KnowledgeGraphNode.NodeKind.PLAYBOOK,
    "motion_brief": KnowledgeGraphNode.NodeKind.MOTION_BRIEF,
}


@dataclass(frozen=True)
class LiveWikiNode:
    """One live page subject, shaped for ``wiki._subject_summary``.

    The attribute names mirror :class:`KnowledgeGraphNode` on purpose: the
    existing summary renderer and page builders consume the same fields, so
    the live read shares one output contract with the derived read.
    """

    id: uuid.UUID
    node_kind: str
    subject_key: str
    display_name: str
    cluster: str
    claim_count: int


def _live_node_id(subject_key: str) -> uuid.UUID:
    return uuid.uuid5(LIVE_NODE_NAMESPACE, str(subject_key))


def live_subject_nodes(
    context: KnowledgeRequestContext,
    *,
    using: str,
) -> list[LiveWikiNode]:
    """The current live page population for this caller, grant-filtered.

    Derived from the same bounded admission plan the nightly snapshot build
    uses, then narrowed to the projections this caller's access grants cover,
    exactly as ``wiki._readable_snapshot_view`` narrows a snapshot. Membership,
    ordering inputs and claim counts come from the same page-identity rule the
    wiki read model consumes — only without the persisted snapshot. A node
    with no readable claim is absent, and a restricted newest claim can never
    surface its text through a node's display name.
    """

    node_cap = _node_cap_for_organization(context, using=using)
    plan = _admission_plan(context, using=using, node_cap=node_cap)
    granted = wiki_services._granted_projections(context, using=using)
    entity_keys = {
        (str(row["object_type"]), str(row["subject_ref"])): str(row["subject_key"])
        for row in plan.entities
    }
    cluster_types = {str(row["cluster"]) for row in plan.clusters}
    entity_view = _entity_read_view(
        context,
        using=using,
        projections=granted,
        entity_keys=entity_keys,
        cluster_types=cluster_types,
    )
    concept_types = [str(row["subject_key"]).split(":", 1)[1] for row in plan.concepts]
    concept_counts: dict[str, int] = {}
    if concept_types:
        concept_counts = dict(
            AcceptedKnowledgeRevision.objects.using(using)
            .filter(
                organization_id=context.organization_id,
                id__in=granted.values("current_revision_id"),
                claim_type__in=concept_types,
            )
            .values("claim_type")
            .annotate(total=Count("id"))
            .values_list("claim_type", "total")
        )
    nodes: list[LiveWikiNode] = []

    def _add(kind: str, row: Any, *, claim_count: int, display_name: str) -> None:
        if claim_count <= 0:
            return
        subject_key = str(row["subject_key"])
        nodes.append(
            LiveWikiNode(
                id=_live_node_id(subject_key),
                node_kind=_LIVE_KIND_BY_PLAN_KIND[kind],
                subject_key=subject_key,
                display_name=display_name,
                cluster=str(row.get("cluster") or ""),
                claim_count=claim_count,
            )
        )

    for row in plan.entities:
        subject_key = str(row["subject_key"])
        _add(
            "entity",
            row,
            claim_count=entity_view.counts.get(subject_key, 0),
            display_name=entity_view.names.get(subject_key)
            or _display_name({}, str(row["subject_ref"])),
        )
    for row in plan.concepts:
        claim_type = str(row["subject_key"]).split(":", 1)[1]
        _add(
            "concept",
            row,
            claim_count=concept_counts.get(claim_type, 0),
            display_name=str(row.get("display_name") or ""),
        )
    for row in plan.clusters:
        object_type = str(row["cluster"])
        _add(
            "cluster",
            row,
            claim_count=entity_view.overflow_counts.get(object_type, 0),
            display_name=_display_name({}, object_type),
        )
    # Governed documents are not claim projections: their admission is the
    # same for every caller (accepted-only document status), so they are not
    # grant-narrowed any more than the snapshot index narrows them.
    for kind, rows in (("playbook", plan.playbooks), ("motion_brief", plan.motion_briefs)):
        for row in rows:
            _add(
                kind,
                row,
                claim_count=int(row.get("claim_count") or 0),
                display_name=str(row.get("display_name") or ""),
            )
    return nodes


def live_nodes(context: KnowledgeRequestContext) -> list[LiveWikiNode]:
    """:func:`live_subject_nodes` in its own bound, read-only unit.

    A caller that reads many pages in one run (the agent filesystem) takes the
    population once here and passes it to :func:`live_index_rows` and
    :func:`live_wiki_page`, instead of paying the whole-org admission plan on
    every page. The nodes are grant-filtered for ``context``; pass them only to
    reads under the same organization and access grants.
    """

    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        wiki_services._bind_database_scope(context, using=knowledge_alias)
        return live_subject_nodes(context, using=knowledge_alias)


def live_index_rows(
    context: KnowledgeRequestContext,
    *,
    exclude: Iterable[str] = (),
    nodes: Iterable[LiveWikiNode] | None = None,
) -> list[dict[str, Any]]:
    """Live index rows this caller may read, minus ``exclude`` subject keys.

    Ordered by ``(kind, subject_key, node_id)`` — the deterministic order the
    snapshot index uses — so a caller merging the two keeps the same order
    contract. ``nodes`` is a population this caller already took with
    :func:`live_nodes`; without it the population is read here.
    """

    excluded = {str(value) for value in exclude}
    nodes = list(nodes) if nodes is not None else live_nodes(context)
    rows = [
        wiki_services._subject_summary(node) for node in nodes if node.subject_key not in excluded
    ]
    rows.sort(key=lambda row: (row["kind"], row["subject_key"], row["node_id"]))
    return rows


def live_wiki_page(
    context: KnowledgeRequestContext,
    *,
    subject_key: str,
    record_receipt: bool = True,
    nodes: Iterable[LiveWikiNode] | None = None,
) -> dict[str, Any]:
    """One live ``wiki_page``-shaped payload for a subject the snapshot lacks.

    Raises :class:`KnowledgeNotFound` when the caller may read no claim for
    the subject, when the subject does not exist, or when its kind cannot be
    addressed — the same failure a snapshot read gives, so the live fallback
    never becomes an existence oracle for restricted content.

    ``nodes`` is a population the caller already took with :func:`live_nodes`
    under the same organization and grants; without it the population is read
    here. It supplies only the node id and the cluster members: every claim,
    citation and grant check below still reads the live accepted rows.
    """

    started = time.monotonic()
    wiki_services._validate_context(context, write=False)
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        wiki_services._bind_database_scope(context, using=knowledge_alias)
        subject_key = str(subject_key)
        kind, parsed = wiki_services._parse_subject_key(subject_key)
        population = (
            list(nodes) if nodes is not None else live_subject_nodes(context, using=knowledge_alias)
        )
        nodes_by_key = {node.subject_key: node for node in population}
        node = nodes_by_key.get(subject_key)
        eligible = wiki_services._granted_projections(context, using=knowledge_alias)
        if kind == "entity":
            result = wiki_services._entity_page(
                context,
                using=knowledge_alias,
                parsed=parsed,
                subject_key=subject_key,
                eligible=eligible,
            )
        elif kind == "concept":
            result = wiki_services._concept_page(
                context,
                using=knowledge_alias,
                claim_type=parsed,
                subject_key=subject_key,
                eligible=eligible,
            )
        elif kind == "playbook":
            result = wiki_services._playbook_page(
                context,
                using=knowledge_alias,
                slug=parsed,
                subject_key=subject_key,
            )
        elif kind == "motion_brief":
            result = wiki_services._motion_brief_page(
                context,
                using=knowledge_alias,
                brief_ref_text=parsed,
                subject_key=subject_key,
            )
        else:
            result = _live_cluster_page(
                object_type=parsed,
                subject_key=subject_key,
                nodes=nodes_by_key.values(),
            )
    result["node_id"] = str(node.id) if node is not None else ""
    result["subject_slug"] = wiki_services.subject_slug_for(
        subject_key,
        (result.get("identity") or {}).get("display_name") or "",
    )
    # Honest temporal basis: this payload is assembled from the live accepted
    # rows at read time, not from a pinned snapshot. The renderer prints the
    # value beside "as of", so a live read never claims a snapshot's time.
    result["snapshot_as_of"] = timezone.now().date().isoformat()
    result["read_basis"] = "live"
    if not record_receipt:
        return result
    return wiki_services._receipted_read(
        context,
        operation="wiki_page",
        request_hash=wiki_services._request_hash("wiki_page", subject_key),
        started=started,
        result=result,
        object_count=len(result.get("claims") or result.get("members") or []) or 1,
    )


def _live_cluster_page(
    *,
    object_type: str,
    subject_key: str,
    nodes: Iterable[LiveWikiNode],
) -> dict[str, Any]:
    """A cluster page over the live entity nodes of one object type.

    Clusters only exist when the node budget folds entities; the live plan
    surfaces the kept entity nodes, which are the same members the snapshot
    cluster would list minus the folded overflow. Every other cluster field is
    constant, exactly like the snapshot builder.
    """

    members = [
        node
        for node in nodes
        if node.node_kind == KnowledgeGraphNode.NodeKind.ENTITY and node.cluster == object_type
    ]
    if not members:
        raise KnowledgeNotFound("wiki subject not found")
    members.sort(key=lambda node: (-node.claim_count, node.subject_key, str(node.id)))
    return {
        "subject_key": subject_key,
        "kind": "cluster",
        "identity": {
            "display_name": wiki_services._display_name({}, object_type),
            "object_type": object_type,
        },
        "claims": [],
        "members": [
            wiki_services._subject_summary(node)
            for node in members[: wiki_services.WIKI_PAGE_CLAIM_LIMIT]
        ],
        "claims_truncated": False,
        "relationships": {"in": [], "out": []},
        "freshness": {
            "oldest_claim_as_of": None,
            "newest_claim_as_of": None,
            "stale_claim_types": [],
        },
        "contradictions_and_invalidations": [],
        "unknowns": {"claim_types": []},
    }


__all__ = [
    "LIVE_NODE_NAMESPACE",
    "LiveWikiNode",
    "live_index_rows",
    "live_nodes",
    "live_subject_nodes",
    "live_wiki_page",
]
