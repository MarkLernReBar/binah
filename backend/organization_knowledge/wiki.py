"""Deterministic read assembly for the governed knowledge wiki.

Slice 2.2 read model on top of the nightly graph snapshot (ADR in
``docs/architecture/components/organization-knowledge.md``: derived,
rebuildable read model). Every function is org-scoped, RLS-bound, bounded,
and receipted. There is no LLM in the read path: pages are structured
templates over accepted, cited knowledge only. The correction affordance
routes into the existing candidate review queue through the governed
intake + compile path and never writes knowledge directly (D26).
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any, Mapping

from django.db import transaction
from django.db.models import Case, Count, IntegerField, Max, Q, QuerySet, Value, When
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Trim
from django.utils import timezone

from command_center.tenant_binding import bound_organization_leg
from tenancy.connection_manager import current_tenant_db_alias

from .derivation import compile_candidate
from .wiki_articles import (
    WIKI_LINK_RELATIONSHIP_TYPE,
    _active_article_map,
    _body_of as _article_body_of,
    _title_of as _article_title_of,
    article_subject_key,
    find_active_article,
    page_slug,
    parse_wiki_links,
)
from .graph_snapshot import (
    _SUBJECT_ID_KEY,
    _SUBJECT_TYPE_KEY,
    _claim_statement,
    _display_name,
    _eligible_projections,
    _entity_read_view,
    _page_identity_rows,
    claim_type_topic_name,
    entity_fallback_name,
    entity_subject_key,
    entity_subject_ref_spellings,
    normalize_entity_subject_ref,
    projection_page_identity,
)
from .lifecycle import _accepted_revision_is_authorized, _existing_replay, _record_result, _with_receipt, expand
from .models import (
    AcceptedKnowledgeInvalidation,
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRelationship,
    AcceptedKnowledgeRevision,
    Brief,
    KnowledgeGraphEdge,
    KnowledgeGraphNode,
    KnowledgeGraphSnapshot as KnowledgeGraphSnapshotModel,
    Playbook,
    PlaybookSlot,
    PlaybookSourceBinding,
)
from .playbook import MAX_EXEMPLARS, brief_display_name
from .registries import knowledge_registry
from .services import (
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _normalize,
    _request_hash,
    _validate_context,
    publish,
)

logger = logging.getLogger(__name__)

#: Page ceilings for the wiki read surface. Every read is bounded by design.
WIKI_INDEX_PAGE_LIMIT = 100
WIKI_PAGE_CLAIM_LIMIT = 200
WIKI_BACKLINK_LIMIT = 100
WIKI_USED_BY_BRIEF_LIMIT = 50

#: Bounded neighborhood shape for the local-graph UI.
NEIGHBORHOOD_MAX_DEPTH = 2
NEIGHBORHOOD_NODE_CAP = 50

#: A claim observed before this window, relative to now, renders as stale.
STALE_CLAIM_DAYS = 30

#: The correction affordance enters governed knowledge as intake evidence from
#: a human operator and compiles into the existing candidate review queue.
CORRECTION_PROVIDER_KEY = "operator_correction"
CORRECTION_COMPILER_KEY = "wiki_correction_compiler"
CORRECTION_CLAIM_TYPE = "wiki_correction"
CORRECTION_EPISTEMIC_CLASS = "asserted"
CORRECTION_NOTE_LIMIT = 2000

#: Human subject slugs (wiki-subject-slugs.v1). The canonical URL form is a
#: stable, injective, kind-qualified slug; ``subject_key`` stays internal wire.
#: Algorithm and test vectors: docs/contracts/organization-knowledge/wiki-subject-slugs.md
#: (mirrored in tests here and in frontend/src/features/knowledge/wiki/wikiAdapter.test.ts).
#: Emission amendment (grant fix): an entity with at least one grant-restricted
#: projection slugs from the sha1 of its wire key, not its identity text, so a
#: restricted claim's wording never surfaces through a URL, an export file
#: name or a ``[[link]]`` — identically for every caller (see the contract).
SLUG_KIND_BY_PREFIX: tuple[tuple[str, str], ...] = (
    ("claim_type:", "concept"),
    ("object_type:", "cluster"),
    ("entity:", "entity"),
    ("playbook:", "playbook"),
    ("motion_brief:", "motion-brief"),
)
ARTICLE_KEY_PREFIX = "article:"
RESERVED_SLUG_PREFIXES: tuple[str, ...] = (
    "concept-",
    "cluster-",
    "entity-",
    "playbook-",
    "motion-brief-",
)
_NON_SLUG_RE = re.compile(r"[^a-z0-9]+")
_BRIEF_NAME_PREFIX_RE = re.compile(r"^\s*motion\s+brief\s*[:\-–—]*\s*", re.IGNORECASE)
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)
_WIRE_KEY_RE = re.compile(r"^(claim_type|object_type|entity|playbook|motion_brief|article):")


def _kebab(value: str) -> str:
    return _NON_SLUG_RE.sub("-", str(value or "").lower()).strip("-")


def _slug_hash(subject_key: str) -> str:
    return hashlib.sha1(str(subject_key or "").encode("utf-8")).hexdigest()[:8]


def _brief_slug_part(display_name: str) -> str:
    """Name-derived part for a motion brief; empty when unusable (UUID/wire/blank)."""

    residue = _BRIEF_NAME_PREFIX_RE.sub("", str(display_name or ""))
    part = _kebab(residue)
    if not part:
        return ""
    if _UUID_RE.match(part) or _WIRE_KEY_RE.match(residue.strip()) or ":" in residue:
        return ""
    return part


def subject_slug_for(subject_key: str, display_name: str = "") -> str:
    """One subject's canonical human slug (pure rule; see the vectors doc).

    Kind-qualified namespaces preserve the model's five-namespace guarantee;
    the article namespace stays bare except when its kebab would shadow a
    reserved kind prefix (then ``article-<kebab>``). ``motion_brief:`` keys
    carry only a UUID, so their human part comes from the display name with a
    stable hash fallback — the UUID itself is never emitted into a URL.
    """

    text = str(subject_key or "").strip()
    if not text:
        return "page"
    lowered = text.lower()
    for prefix, kind in SLUG_KIND_BY_PREFIX:
        if lowered.startswith(prefix):
            rest = text[len(prefix) :]
            if kind == "entity":
                part = _kebab(rest.rsplit(":", 1)[-1])
            elif kind == "motion-brief":
                part = _brief_slug_part(display_name)
            else:
                part = _kebab(rest)
            return f"{kind}-{part}" if part else f"{kind}-h{_slug_hash(text)}"
    bare = text[len(ARTICLE_KEY_PREFIX) :] if lowered.startswith(ARTICLE_KEY_PREFIX) else text
    part = _kebab(bare)
    if not part:
        return f"article-h{_slug_hash(text)}"
    if part.startswith(RESERVED_SLUG_PREFIXES) or part.startswith("article-"):
        return f"article-{part}"
    return part


def _snapshot_slug_for(
    subject_key: str,
    display_name: str,
    *,
    restricted_entity_keys: frozenset[str],
) -> str:
    """The snapshot emission rule: the pure slug, except restricted entities.

    An entity with at least one grant-restricted projection slugs from the
    sha1 of its wire key (object type + subject ref). An entity's subject_ref
    is an identifier in the common case, but intake paths may key an entity
    by a name (the Aria knowledge fixtures do), and that name can be a
    restricted claim's wording, so the ref text must never reach a URL, an
    export file name or a ``[[link]]``.
    """

    if subject_key in restricted_entity_keys:
        return f"entity-h{_slug_hash(subject_key)}"
    return subject_slug_for(subject_key, display_name)


def _restricted_entity_subject_keys(
    context: KnowledgeRequestContext,
    *,
    using: str,
) -> frozenset[str]:
    """Entity subject keys with at least one grant-restricted projection.

    Caller-independent by construction — whether a projection requires
    grants never depends on who is asking — so every caller of one snapshot
    derives the same slug for the same subject (a link copied by one member
    must work for another). Keys are the payload-derived page identities
    (``projection_page_identity``) -- the same composition the snapshot nodes
    use -- so a page whose members include a restricted claim slugs from the
    non-sensitive rule exactly like any other entity page.
    """

    rows = _eligible_projections(context, using=using).exclude(
        required_access_grants=[]
    )
    return frozenset(
        entity_subject_key(*row.identity)
        for row in _page_identity_rows(context, using=using, projections=rows)
    )


def _unique_subject_slugs(
    pairs: list[tuple[str, str]],
    *,
    restricted_entity_keys: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Per-snapshot unique-pass: sorted subject_key; first keeps the clean slug."""

    computed: dict[str, str] = {}
    groups: dict[str, list[str]] = {}
    for subject_key, display_name in pairs:
        key = str(subject_key or "")
        slug = _snapshot_slug_for(
            key, display_name, restricted_entity_keys=restricted_entity_keys
        )
        computed[key] = slug
        groups.setdefault(slug, []).append(key)
    resolved: dict[str, str] = {}
    for slug, keys in groups.items():
        for position, key in enumerate(sorted(set(keys))):
            resolved[key] = slug if position == 0 else f"{slug}-h{_slug_hash(key)}"
    return resolved


def _subject_slug_map(context: KnowledgeRequestContext, snapshot) -> dict[str, str]:
    """Unique-passed slug map for one org+snapshot (bounded by node caps).

    Entities with at least one grant-restricted projection slug from the
    non-sensitive rule, identically for every caller (wiki-subject-slugs.v1
    emission amendment).

    THE BIND SITS HERE, AT THE LEAF, RATHER THAN AT ANY CALL SITE. The node
    read and ``_restricted_entity_subject_keys``' reads are organization-scoped,
    and this helper is reached with NO enclosing read atomic from
    ``resolve_subject_address`` -- the resolver the wiki page read dispatch calls
    for every bare-slug address. Its other callers (``wiki_index``,
    ``wiki_page``, ``wiki_backlinks``, ``graph_neighborhood``, ``open_loops_page``,
    ``build_wiki_export``) already hold a bind, which the leg passes through.
    Unbound, the node read matches no row under the fail-closed policy, the map
    comes back empty, and a slug the index just emitted resolves to nothing.
    """

    knowledge_alias = current_tenant_db_alias()
    with bound_organization_leg(context.organization_id, using=knowledge_alias):
        pairs = list(
            KnowledgeGraphNode.objects.using(knowledge_alias)
            .filter(
                organization_id=context.organization_id,
                snapshot_id=snapshot.id,
            )
            .order_by("subject_key", "id")
            .values_list("subject_key", "display_name")
        )
        return _unique_subject_slugs(
            [(key, name or "") for key, name in pairs],
            restricted_entity_keys=_restricted_entity_subject_keys(
                context, using=knowledge_alias
            ),
        )


def _find_snapshot_node(context: KnowledgeRequestContext, snapshot, subject_key: str):
    """The one graph node a subject key names in ``snapshot``, or ``None``.

    THE BIND SITS HERE, AT THE LEAF. ``resolve_subject_address`` and
    ``_snapshot_node_by_subject_key`` both read through this helper with no
    enclosing read atomic, and the wiki page read dispatch reaches both. Unbound,
    the read matches no row under the fail-closed policy and a present node 404s.
    A caller that already holds a bind passes through the leg unchanged.
    """

    knowledge_alias = current_tenant_db_alias()
    with bound_organization_leg(context.organization_id, using=knowledge_alias):
        return (
            KnowledgeGraphNode.objects.using(knowledge_alias)
            .filter(
                organization_id=context.organization_id,
                snapshot_id=snapshot.id,
                subject_key=subject_key,
            )
            .first()
        )


class KnowledgeSubjectAmbiguous(KnowledgeNotFound):
    """A human slug addresses more than one governed subject; fail closed.

    Subclass of :class:`KnowledgeNotFound`, so every existing caller keeps
    its generic-refusal behavior and HTTP body; the read dispatch (views)
    uses the subtype to refuse instead of falling back to the article
    create shell.
    """


def resolve_subject_address(
    context: KnowledgeRequestContext, snapshot, text: str
) -> str | None:
    """The governed subject key behind an address, or ``None`` when none.

    Same precedence as :func:`_resolve_subject_key`, but an address that
    matches no governed subject returns ``None`` instead of raising. The read
    dispatch (views) needs that distinction: the empty-article create shell
    applies ONLY to an address that resolves to no governed subject, while an
    address that resolves to one is served (or fails closed) as the governed
    page it is -- resolution is caller-independent, so accessibility is judged
    after the address resolves, never instead of resolving it.
    """

    raw = _normalize(str(text or ""), "subject_key", max_length=700)
    if not raw:
        return None
    if _find_snapshot_node(context, snapshot, raw) is not None:
        return raw
    candidate = raw.lower()
    hits = sorted(
        key for key, slug in _subject_slug_map(context, snapshot).items() if slug == candidate
    )
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise KnowledgeSubjectAmbiguous("wiki page not found")
    return None


def _resolve_subject_key(context: KnowledgeRequestContext, snapshot, text: str) -> str:
    """Canonical wire key for a URL/addressing form.

    Precedence (wiki-subject-slugs.v1): exact ``subject_key``, then the
    snapshot's unique-passed ``subject_slug`` set, then not found. A slug that
    matches more than one subject fails closed. Article-namespace subjects are
    served by the article substrate layer (wiki_articles); reaching this
    resolver with one still raises, exactly as before.
    """

    resolved = resolve_subject_address(context, snapshot, text)
    if resolved is None:
        raise KnowledgeNotFound("wiki subject not found")
    return resolved


def _bounded_page(offset: int, limit: int, ceiling: int) -> tuple[int, int]:
    offset = int(offset)
    limit = int(limit)
    if offset < 0 or not 1 <= limit <= ceiling:
        raise KnowledgeServiceError(
            f"page limit must be between 1 and {ceiling}, offset non-negative"
        )
    return offset, limit


def _receipted_read(
    context: KnowledgeRequestContext,
    *,
    operation: str,
    request_hash: str,
    started: float,
    result: dict[str, Any],
    object_count: int,
) -> dict[str, Any]:
    """Record the read receipt for one bounded, org-scoped read.

    The full result is stored in the receipt so a same-request replay returns
    the same shape as the original response (matches the expand contract).
    """

    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        replay = _existing_replay(
            context,
            operation=operation,
            request_hash=request_hash,
            bind_access_grants=True,
        )
        if replay is not None:
            return _with_receipt(*replay)
        receipt = _record_result(
            context,
            operation=operation,
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=object_count,
        )
    return _with_receipt(result, receipt)


def _serving_snapshot(context: KnowledgeRequestContext, *, using: str):
    """The organization's READY serving snapshot on an already-bound session.

    A pure bound query: the caller holds the live organization bind on
    ``using``, so reading the serving snapshot adds no second organization
    bind. ``_require_snapshot`` opens that bind; a caller inside its own bound
    transaction (the workspace summary) reuses it. Returns ``None`` before the
    first snapshot build.
    """

    return (
        KnowledgeGraphSnapshotModel.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            status=KnowledgeGraphSnapshotModel.Status.READY,
        )
        .order_by("-snapshot_day", "-built_at", "-id")
        .first()
    )


def _require_snapshot(context: KnowledgeRequestContext):
    """The organization's serving snapshot, or a 404 before any build.

    Direct bounded query rather than ``latest_ready_snapshot`` so write-scoped
    callers (the correction affordance) can locate the serving snapshot without
    holding read permission; the RLS bind is the same primitive.
    """

    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        snapshot = _serving_snapshot(context, using=knowledge_alias)
    if snapshot is None:
        raise KnowledgeNotFound("knowledge graph snapshot not found")
    return snapshot


def _snapshot_as_of(snapshot) -> str:
    stats = snapshot.stats or {}
    return str(stats.get("as_of") or snapshot.snapshot_day.isoformat())


def _snapshot_node_by_subject_key(
    context: KnowledgeRequestContext,
    snapshot,
    subject_key: str,
):
    node = _find_snapshot_node(context, snapshot, subject_key)
    if node is None:
        raise KnowledgeNotFound("wiki subject not found")
    return node


def _parse_subject_key(subject_key: str) -> tuple[str, Any]:
    text = _normalize(str(subject_key or ""), "subject_key", max_length=700)
    if text.startswith("claim_type:"):
        return "concept", text.split(":", 1)[1]
    if text.startswith("object_type:"):
        return "cluster", text.split(":", 1)[1]
    if text.startswith("entity:"):
        object_type, _, subject_ref = text[len("entity:") :].partition(":")
        if object_type and subject_ref:
            return "entity", (object_type, normalize_entity_subject_ref(subject_ref))
    if text.startswith("playbook:"):
        slug = text.split(":", 1)[1]
        if slug:
            return "playbook", slug
    if text.startswith("motion_brief:"):
        brief_ref = text.split(":", 1)[1]
        if brief_ref:
            return "motion_brief", brief_ref
    raise KnowledgeNotFound("wiki subject not found")


def canonical_subject_key(subject_key: str) -> str:
    """The one wire form of a subject key: composed exactly once, never doubled."""
    kind, parsed = _parse_subject_key(subject_key)
    if kind == "entity":
        object_type, subject_ref = parsed
        return entity_subject_key(object_type, subject_ref)
    return _normalize(str(subject_key or ""), "subject_key", max_length=700)


_SUBJECT_KEY_PREFIXES = ("claim_type:", "object_type:", "entity:", "playbook:", "motion_brief:")


def _address_subject(context: KnowledgeRequestContext, snapshot, text: str) -> str:
    """Address a subject from either accepted form.

    A wire-key shape is canonicalized first (compose-once; a doubled key
    cleans up before any lookup, and a malformed key fails right here), then
    a human slug resolves to its wire key. A string with no key prefix is
    never parsed as a key: it goes to the resolver, which fails closed.
    """
    raw = str(text or "")
    if raw.startswith(_SUBJECT_KEY_PREFIXES):
        raw = canonical_subject_key(raw)
    return _resolve_subject_key(context, snapshot, raw)


def _subject_summary(
    node,
    slug_map: Mapping[str, str] | None = None,
    *,
    claim_count: int | None = None,
    display_name: str | None = None,
) -> dict[str, Any]:
    """One index row; ``display_name`` overrides a snapshot name the
    caller's grants do not cover (the snapshot builds it org-wide)."""

    subject_key = node.subject_key
    name = node.display_name if display_name is None else display_name
    subject_slug = (slug_map or {}).get(subject_key) or subject_slug_for(subject_key, name)
    return {
        "node_id": str(node.id),
        "kind": node.node_kind,
        "subject_key": subject_key,
        "subject_slug": subject_slug,
        "display_name": name,
        "cluster": node.cluster,
        "claim_count": node.claim_count if claim_count is None else claim_count,
    }


def _granted_projections(
    context: KnowledgeRequestContext,
    *,
    using: str,
):
    """Eligible projections this caller's access grants cover.

    The same grant rule every other Organization Knowledge read path applies
    (the review queue, claim detail, browse, relationships): a projection
    whose ``required_access_grants`` the caller does not hold reads as though
    it carried no accepted claim. Where nothing is restricted the result is
    the eligible set itself, so unrestricted callers see byte-identical
    output.
    """

    grants = list(context.access_grants)
    return _eligible_projections(context, using=using).filter(
        Q(required_access_grants=[]) | Q(required_access_grants__contained_by=grants)
    )


def _has_hidden_projections(context: KnowledgeRequestContext, *, using: str) -> bool:
    """Whether any eligible projection sits outside this caller's grants."""

    grants = list(context.access_grants)
    return (
        _eligible_projections(context, using=using)
        .exclude(Q(required_access_grants=[]) | Q(required_access_grants__contained_by=grants))
        .exists()
    )


def _entity_node_leaf(node) -> str:
    """One entity snapshot node's leaf subject ref, from its composed key."""

    prefix = f"entity:{node.cluster}:"
    if not node.subject_key.startswith(prefix) or len(node.subject_key) == len(prefix):
        raise KnowledgeServiceError(
            f"snapshot node {node.subject_key!r} does not carry its cluster's " "entity identity"
        )
    return node.subject_key[len(prefix) :]


def _readable_snapshot_view(
    context: KnowledgeRequestContext,
    *,
    using: str,
    snapshot,
) -> tuple[dict[uuid.UUID, int], dict[str, str]]:
    """Per-node readable claim counts and caller-readable display names.

    Entity nodes count the caller's granted projections for their leaf
    identity and re-derive their display name the way the snapshot build
    does — the newest NAME-BEARING current revision among the identity's
    granted current claims (deterministic created-then-id tiebreak),
    falling back to the leaf-derived name — but over the caller's granted
    projections only, because the snapshot builds that name
    organization-wide and a restricted newest claim would leak its text as
    the label. Nodes with no granted projection fall back to the
    leaf-derived name ``_display_name`` gives a missing payload. Concept
    nodes count granted current revisions of the claim type (their names are
    claim-type labels, never claim content) and an overflow cluster counts
    the granted projections no admitted entity node represents (its name is
    the humanized object type). Playbook and motion-brief documents carry no
    claim projections, so they keep their snapshot ``claim_count`` and
    title. A claim-bearing node with no readable claim is absent from the
    counts — exactly the set ``wiki_index``, cluster member lists and the
    backlink partner filter consume. The snapshot build stays
    organization-wide by design (G9); this re-derivation is what the
    caller's grants allow to surface from it.
    """

    granted = _granted_projections(context, using=using)
    nodes = list(
        KnowledgeGraphNode.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            snapshot_id=snapshot.id,
        )
        .order_by("node_kind", "subject_key", "id")
    )
    counts: dict[uuid.UUID, int] = {}
    entity_nodes: dict[str, list[Any]] = {}
    concept_nodes: dict[str, Any] = {}
    cluster_nodes: dict[str, Any] = {}
    for node in nodes:
        if node.node_kind == KnowledgeGraphNode.NodeKind.ENTITY:
            entity_nodes.setdefault(node.cluster, []).append(node)
        elif node.node_kind == KnowledgeGraphNode.NodeKind.CONCEPT:
            if node.subject_key.startswith("claim_type:"):
                concept_nodes[node.subject_key.split(":", 1)[1]] = node
            elif node.subject_key.startswith("object_type:"):
                cluster_nodes[node.subject_key.split(":", 1)[1]] = node
        else:
            counts[node.id] = node.claim_count
    entity_view = _entity_read_view(
        context,
        using=using,
        projections=granted,
        entity_keys={
            (object_type, _entity_node_leaf(node)): node.subject_key
            for object_type, group in entity_nodes.items()
            for node in group
        },
        cluster_types=cluster_nodes,
    )
    names: dict[str, str] = {}
    for group in entity_nodes.values():
        for node in group:
            readable = entity_view.counts.get(node.subject_key, 0)
            if readable:
                counts[node.id] = readable
            names[node.subject_key] = entity_view.names.get(node.subject_key) or entity_fallback_name(
                node.cluster, _entity_node_leaf(node)
            )
    if concept_nodes:
        type_counts = dict(
            AcceptedKnowledgeRevision.objects.using(using)
            .filter(
                organization_id=context.organization_id,
                id__in=granted.values("current_revision_id"),
                claim_type__in=sorted(concept_nodes),
            )
            .values("claim_type")
            .annotate(total=Count("id"))
            .values_list("claim_type", "total")
        )
        for claim_type, node in concept_nodes.items():
            total = type_counts.get(claim_type, 0)
            if total:
                counts[node.id] = total
    for object_type, node in cluster_nodes.items():
        overflow = entity_view.overflow_counts.get(object_type, 0)
        if overflow:
            counts[node.id] = overflow
    return counts, names


def _index_nodes(context: KnowledgeRequestContext, snapshot, *, using: str):
    """The governed page population the wiki index lists for this caller.

    Shared by :func:`wiki_index` and the workspace page count
    (:func:`_index_node_count`), so a page-unit count and the page list can
    never diverge. The grant rule applies to the
    caller, not the snapshot: a subject with no readable claim is absent and
    per-subject claim counts recompute from the caller's granted claims only,
    and a restricted newest claim must not surface its text through the row's
    display name (the snapshot builds that name org-wide). The filter runs
    before the window so pagination counts what the caller may actually read.
    Callers whose grants cover everything keep today's snapshot rows
    byte-identical.
    """

    nodes = KnowledgeGraphNode.objects.using(using).filter(
        organization_id=context.organization_id,
        snapshot_id=snapshot.id,
    )
    readable_counts: dict[uuid.UUID, int] | None = None
    readable_names: dict[str, str] | None = None
    if _has_hidden_projections(context, using=using):
        readable_counts, readable_names = _readable_snapshot_view(
            context, using=using, snapshot=snapshot
        )
        nodes = nodes.filter(id__in=list(readable_counts))
    return nodes, readable_counts, readable_names


_WIKI_INDEX_SNAPSHOT_KINDS: frozenset[str] = frozenset(
    {
        KnowledgeGraphNode.NodeKind.CONCEPT,
        KnowledgeGraphNode.NodeKind.ENTITY,
        KnowledgeGraphNode.NodeKind.PLAYBOOK,
        KnowledgeGraphNode.NodeKind.MOTION_BRIEF,
    }
)
WIKI_INDEX_ARTICLE_KIND = "wiki_article"
WIKI_INDEX_KINDS: frozenset[str] = _WIKI_INDEX_SNAPSHOT_KINDS | {WIKI_INDEX_ARTICLE_KIND}


def _selectable_article_index_rows(
    context: KnowledgeRequestContext,
    *,
    using: str,
) -> list[dict[str, Any]]:
    """Selectable ``wiki_article`` subjects (authored articles + accepted native BrainPages)."""
    from django.db.models import Exists
    from .article_context import _agent_saved_receipts
    from .brain_reads import _visibility_scope, _visible_rows
    from .models import BrainPage, KnowledgeRevision
    from .wiki_articles import _active_article_objects, _hidden_slugs, _objects

    hidden = _hidden_slugs(context.organization_id)
    all_article_slugs = (
        set(_objects(context.organization_id).values_list("source_ref", flat=True))
        | hidden
    )
    active_revisions = list(
        KnowledgeRevision.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            id__in=_active_article_objects(context.organization_id).values(
                "current_revision_id"
            ),
        )
        .exclude(knowledge_object__source_ref__in=hidden)
        .filter(~Exists(_agent_saved_receipts(context.organization_id)))
        .select_related("knowledge_object")
        .order_by("knowledge_object__source_ref", "id")
    )
    candidates: list[tuple[str, str, str]] = []
    seen_keys: set[str] = set()
    for rev in active_revisions:
        payload = rev.payload if isinstance(rev.payload, Mapping) else {}
        body = str(payload.get("body") or "").strip()
        if not body:
            continue
        slug = page_slug(str(rev.knowledge_object.source_ref))
        if not slug:
            continue
        subject_key = article_subject_key(slug)
        if len(subject_key) > 128 or subject_key in seen_keys:
            continue
        seen_keys.add(subject_key)
        title = str(payload.get("title") or slug).strip() or slug
        candidates.append((subject_key, title, "articles"))

    brain_pages = list(
        BrainPage.objects.using(using)
        .for_organization(context.organization_id)
        .filter(
            status=BrainPage.Status.ACCEPTED,
            source_projection_id__isnull=True,
        )
        .exclude(page_type__in=("index", "outcome"))
        .order_by("slug", "id")
    )
    reader, org_obj = _visibility_scope(context)
    for page in _visible_rows(brain_pages, reader, org_obj):
        slug = page_slug(page.slug)
        if not slug or slug != page.slug or slug in all_article_slugs:
            continue
        if not str(page.body or "").strip():
            continue
        subject_key = article_subject_key(slug)
        if len(subject_key) > 128 or subject_key in seen_keys:
            continue
        seen_keys.add(subject_key)
        title = str(page.title or slug).strip() or slug
        candidates.append((subject_key, title, str(page.page_type or "articles")))

    candidates.sort(key=lambda item: (item[0], item[1]))
    slug_map = _unique_subject_slugs([(key, title) for key, title, _cluster in candidates])
    return [
        {
            "node_id": subject_key,
            "kind": WIKI_INDEX_ARTICLE_KIND,
            "subject_key": subject_key,
            "subject_slug": slug_map.get(subject_key) or subject_slug_for(subject_key, title),
            "display_name": title,
            "cluster": cluster,
            "claim_count": 0,
        }
        for subject_key, title, cluster in candidates
    ]


def wiki_index(
    context: KnowledgeRequestContext,
    *,
    offset: int = 0,
    limit: int = WIKI_INDEX_PAGE_LIMIT,
    kind: str = "",
) -> dict[str, Any]:
    """Pageable wiki subjects from the latest ready snapshot (or selectable articles when kind='wiki_article')."""

    _validate_context(context, write=False)
    offset, limit = _bounded_page(offset, limit, WIKI_INDEX_PAGE_LIMIT)
    normalized_kind = str(kind or "").strip()
    if normalized_kind and normalized_kind not in WIKI_INDEX_KINDS:
        raise KnowledgeServiceError(f"unknown wiki index kind {normalized_kind!r}")
    request_hash = (
        _request_hash("wiki_index", offset, limit, normalized_kind)
        if normalized_kind
        else _request_hash("wiki_index", offset, limit)
    )
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    if normalized_kind == WIKI_INDEX_ARTICLE_KIND:
        with transaction.atomic(using=knowledge_alias):
            _bind_database_scope(context, using=knowledge_alias)
            snapshot = _serving_snapshot(context, using=knowledge_alias)
            all_rows = _selectable_article_index_rows(context, using=knowledge_alias)
        window = all_rows[offset : offset + limit + 1]
        has_more = len(window) > limit
        result = {
            "snapshot_id": str(snapshot.id) if snapshot is not None else "",
            "snapshot_as_of": _snapshot_as_of(snapshot) if snapshot is not None else "",
            "subjects": window[:limit],
            "pagination": {"offset": offset, "limit": limit, "has_more": has_more},
        }
        return _receipted_read(
            context,
            operation="wiki_index",
            request_hash=request_hash,
            started=started,
            result=result,
            object_count=len(result["subjects"]),
        )
    snapshot = _require_snapshot(context)
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        nodes, readable_counts, readable_names = _index_nodes(
            context, snapshot, using=knowledge_alias
        )
        if normalized_kind:
            nodes = nodes.filter(node_kind=normalized_kind)
        rows = list(
            nodes.annotate(
                _is_non_brain_node=Case(
                    When(subject_key__startswith="entity:brain_", then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            ).order_by("node_kind", "_is_non_brain_node", "subject_key", "id")[
                offset : offset + limit + 1
            ]
        )
        # The slug map reads KnowledgeGraphNode on this alias, so it is built
        # INSIDE the bound atomic.  Issued after the atomic closed it ran with
        # app.org_id unset and returned an empty map under a role without
        # BYPASSRLS, silently flattening every subject slug.
        slug_map = _subject_slug_map(context, snapshot)
    has_more = len(rows) > limit
    result = {
        "snapshot_id": str(snapshot.id),
        "snapshot_as_of": _snapshot_as_of(snapshot),
        "subjects": [
            _subject_summary(
                node,
                slug_map,
                claim_count=(readable_counts[node.id] if readable_counts is not None else None),
                display_name=(
                    (readable_names or {}).get(node.subject_key)
                    if readable_names is not None
                    else None
                ),
            )
            for node in rows[:limit]
        ],
        "pagination": {"offset": offset, "limit": limit, "has_more": has_more},
    }
    return _receipted_read(
        context,
        operation="wiki_index",
        request_hash=request_hash,
        started=started,
        result=result,
        object_count=len(result["subjects"]),
    )


def _index_node_count(context: KnowledgeRequestContext, snapshot, *, using: str) -> int:
    """How many governed wiki pages one serving snapshot lists for this caller.

    The exact population :func:`wiki_index` pages for the same snapshot -- the
    same :func:`_index_nodes` call and the same caller-grant rule -- so a
    page-unit count reconciles with the page list. A pure bound query: the
    caller holds the live organization bind on ``using``. The workspace
    summary reads the serving snapshot and this count inside its own bound
    transaction, so the count adds no second organization bind to the browse.
    """

    nodes, _readable_counts, _readable_names = _index_nodes(
        context, snapshot, using=using
    )
    return nodes.count()


def _citation_rows(revision) -> dict[str, Any]:
    source = revision.candidate.source_revision.knowledge_object
    return {
        "source_type": source.provider_key,
        "locator": source.source_ref,
        "as_of": revision.as_of.isoformat(),
    }


def _claim_row(revision, *, claim_text: str) -> dict[str, Any]:
    return {
        "revision_id": str(revision.id),
        "claim_type": revision.claim_type,
        "epistemic_class": revision.epistemic_class,
        "as_of": revision.as_of.isoformat(),
        "claim_text": claim_text,
        "citation": _citation_rows(revision),
    }


def _related_display_name(name: str | None) -> str:
    """The one translated fallback for a related page's name — never a raw id."""
    text = str(name or "").strip()
    return text if text and text != "Knowledge" else "Related item"


def _projection_link_targets(
    context: KnowledgeRequestContext,
    *,
    using: str,
    projection_ids: set[uuid.UUID],
) -> dict[uuid.UUID, tuple[str, str | None]]:
    """Each related projection's short name and the wiki subject key of its page.

    Both come from the projection's current revision through
    ``projection_page_identity``, the one rule every read surface uses for page
    identity, so the key names the page a reader opens for that neighbour. A
    projection whose identity has no type or no leaf has no page: its key is
    ``None`` and the link stays a name only.
    """
    if not projection_ids:
        return {}
    rows = AcceptedKnowledgeRevision.objects.using(using).filter(
        organization_id=context.organization_id,
        projection_id__in=projection_ids,
        id__in=AcceptedKnowledgeProjection.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            id__in=projection_ids,
            current_revision_id__isnull=False,
        )
        .values("current_revision_id"),
    )
    # A sentence-only payload still gets its short name from its page
    # identity's subject portion; the raw projection id is never a name (falls
    # through to the caller's translated fallback).
    targets: dict[uuid.UUID, tuple[str, str | None]] = {}
    for row in rows.values(
        "projection_id",
        "payload",
        "projection__object_type",
        "projection__subject_ref",
    ):
        object_type, subject_ref = projection_page_identity(
            row["projection__object_type"],
            row["projection__subject_ref"],
            row["payload"],
        )
        try:
            subject_key: str | None = entity_subject_key(object_type, subject_ref)
        except KnowledgeServiceError:
            # The link stays a name only. Log the id, never the payload, so a page
            # identity that lost its type or leaf is visible to an operator.
            logger.warning(
                "wiki link target has no page key projection=%s", row["projection_id"]
            )
            subject_key = None
        targets[row["projection_id"]] = (
            _display_name(row["payload"], subject_ref, empty=""),
            subject_key,
        )
    return targets


def _relationships_for(
    context: KnowledgeRequestContext,
    *,
    using: str,
    eligible,
    subject_projection_ids: set[uuid.UUID],
) -> dict[str, list[dict[str, Any]]]:
    invalidated_revision_ids = AcceptedKnowledgeInvalidation.objects.using(
        using
    ).filter(organization_id=context.organization_id).values("revision_id")
    outgoing = list(
        AcceptedKnowledgeRelationship.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            source_projection_id__in=subject_projection_ids,
            target_projection__in=eligible,
        )
        .exclude(evidence_revision_id__in=invalidated_revision_ids)
        .values_list(
            "target_projection_id", "relationship_type", "evidence_revision_id"
        )[: WIKI_PAGE_CLAIM_LIMIT]
    )
    incoming = list(
        AcceptedKnowledgeRelationship.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            target_projection_id__in=subject_projection_ids,
            source_projection__in=eligible,
        )
        .exclude(evidence_revision_id__in=invalidated_revision_ids)
        .values_list(
            "source_projection_id", "relationship_type", "evidence_revision_id"
        )[: WIKI_PAGE_CLAIM_LIMIT]
    )
    targets = _projection_link_targets(
        context,
        using=using,
        projection_ids={row[0] for row in outgoing} | {row[0] for row in incoming},
    )

    def row(projection_id, relationship_type, evidence_revision_id) -> dict[str, Any]:
        name, subject_key = targets.get(projection_id, ("", None))
        return {
            "relationship_type": relationship_type,
            "evidence_revision_id": str(evidence_revision_id) if evidence_revision_id else None,
            "other_display_name": _related_display_name(name),
            # The neighbour's own page, so a reader can walk the link. Only
            # eligible (granted, accepted) neighbours reach this row at all.
            "other_subject_key": subject_key,
        }

    return {"out": [row(*values) for values in outgoing], "in": [row(*values) for values in incoming]}


def _stale_claim_types(claims: list[dict[str, Any]]) -> list[str]:
    cutoff = timezone.now().astimezone(dt_timezone.utc).replace(tzinfo=None) - timedelta(
        days=STALE_CLAIM_DAYS
    )
    stale: set[str] = set()
    for claim in claims:
        as_of = datetime.fromisoformat(claim["as_of"])
        if timezone.is_aware(as_of):
            as_of = as_of.astimezone(dt_timezone.utc).replace(tzinfo=None)
        if as_of < cutoff:
            stale.add(claim["claim_type"])
    return sorted(stale)


def _unknown_claim_types(present: set[str]) -> list[str]:
    """Registered claim types with no accepted claim on this subject."""

    registered = sorted(str(contract.key) for contract in knowledge_registry.claim_types.values())
    return [claim_type for claim_type in registered if claim_type not in present]


def _invalidation_rows(
    context: KnowledgeRequestContext,
    *,
    using: str,
    projections,
) -> list[dict[str, Any]]:
    rows = list(
        AcceptedKnowledgeInvalidation.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            revision__projection__in=projections,
        )
        .select_related("revision")
        .order_by("-created_at")[:50]
    )
    return [
        {
            "revision_id": str(row.revision_id),
            "reason": row.reason,
            "invalidated_at": row.created_at.isoformat(),
        }
        for row in rows
    ]


def wiki_page(
    context: KnowledgeRequestContext,
    *,
    subject_key: str,
    record_receipt: bool = True,
) -> dict[str, Any]:
    """Deterministic, bounded, accepted-only assembly for one wiki subject.

    ``record_receipt=False`` skips only the per-read receipt; authorization,
    scope binding, replay checks on other operations and every filter stay
    identical. The Brain export (Slice 8b) uses it so one export writes
    exactly one ``wiki_export`` receipt instead of one receipt per page.
    """

    _validate_context(context, write=False)
    snapshot = _require_snapshot(context)
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        # Addressing (``_address_subject`` -> ``_find_snapshot_node`` and
        # ``_subject_slug_map``), the node lookup and the slug map all read
        # KnowledgeGraphNode on this alias.  They are issued INSIDE the bound
        # atomic: outside it they ran with app.org_id unset and matched zero
        # rows under a role without BYPASSRLS, so every slug address resolved
        # to "wiki subject not found" and every page 404'd, silently.
        subject_key = _address_subject(context, snapshot, subject_key)
        kind, parsed = _parse_subject_key(subject_key)
        request_hash = _request_hash("wiki_page", subject_key)
        started = time.monotonic()
        node = _snapshot_node_by_subject_key(context, snapshot, subject_key)
        slug_map = _subject_slug_map(context, snapshot)
        # The grant rule applies at the source: every page builder below
        # (claims, freshness, unknowns, invalidations, relationships) derives
        # from the caller's granted projections only, so no derived field
        # can carry a hidden claim's trace.
        eligible = _granted_projections(context, using=knowledge_alias)
        if kind == "entity":
            result = _entity_page(
                context,
                using=knowledge_alias,
                parsed=parsed,
                subject_key=subject_key,
                eligible=eligible,
            )
        elif kind == "concept":
            result = _concept_page(
                context,
                using=knowledge_alias,
                claim_type=parsed,
                subject_key=subject_key,
                eligible=eligible,
                slug_map=slug_map,
            )
        elif kind == "playbook":
            result = _playbook_page(
                context,
                using=knowledge_alias,
                slug=parsed,
                subject_key=subject_key,
            )
        elif kind == "motion_brief":
            result = _motion_brief_page(
                context,
                using=knowledge_alias,
                brief_ref_text=parsed,
                subject_key=subject_key,
            )
        else:
            result = _cluster_page(
                context,
                using=knowledge_alias,
                snapshot=snapshot,
                object_type=parsed,
                subject_key=subject_key,
            )
    result["node_id"] = str(node.id)
    # The slug fallback prefers the page identity's display name — for an
    # entity page that name comes from the caller's newest granted revision,
    # so a restricted newest claim never leaks its text through the slug. The
    # slug map covers every snapshot node, so this fallback path is inert for
    # full-grant callers.
    result["subject_slug"] = slug_map.get(node.subject_key) or subject_slug_for(
        node.subject_key,
        (result.get("identity") or {}).get("display_name") or node.display_name,
    )
    result["snapshot_as_of"] = _snapshot_as_of(snapshot)
    if not record_receipt:
        return result
    return _receipted_read(
        context,
        operation="wiki_page",
        request_hash=request_hash,
        started=started,
        result=result,
        object_count=len(result.get("claims") or result.get("members") or []) or 1,
    )


def _current_revision_filter(
    projections: QuerySet[AcceptedKnowledgeProjection] | list[AcceptedKnowledgeProjection],
) -> Q:
    """Claim rows a page may render: each projection's CURRENT revision only.

    A correction appends a revision and moves ``current_revision_id``; the
    superseded revision stays on record (history, the explicit revision
    routes) but is no longer claim truth. Selection is by pointer identity,
    never by ``as_of`` or id order, and never falls back to an older
    revision when the current one is excluded. ``projections`` is a
    projection queryset (matched as a subquery) or a materialized list.
    """

    if isinstance(projections, QuerySet):
        return Q(
            projection__in=projections,
            id__in=projections.values("current_revision_id"),
        )
    current_ids = {
        projection.current_revision_id
        for projection in projections
        if projection.current_revision_id is not None
    }
    return Q(projection__in=projections, id__in=current_ids)


def _member_projections(
    context: KnowledgeRequestContext,
    *,
    using: str,
    eligible,
    identity: tuple[str, str],
) -> list[AcceptedKnowledgeProjection]:
    """Eligible projections that are member claims of one page identity.

    Payload-derived page membership decides this in Python --
    ``projection_page_identity``, the one rule every read surface applies --
    so the read can never disagree with the snapshot about which records a
    page holds. The ORM only narrows candidates: records whose current
    revision payload names the subject (trimmed text match) plus records
    declaring that identity whose payload names no subject at all. Member
    order is deterministic and the page's claim ceiling bounds the list.
    """

    object_type, subject_ref = identity
    revisions = AcceptedKnowledgeRevision.objects.using(using).filter(
        organization_id=context.organization_id,
        id__in=eligible.values("current_revision_id"),
    ).annotate(
        _subject_type=Trim(KeyTextTransform(_SUBJECT_TYPE_KEY, "payload")),
        _subject_id=Trim(KeyTextTransform(_SUBJECT_ID_KEY, "payload")),
    )
    named = revisions.filter(_subject_type=object_type, _subject_id=subject_ref)
    naming_any = (
        revisions.exclude(_subject_type=None)
        .exclude(_subject_type="")
        .exclude(_subject_id=None)
        .exclude(_subject_id="")
    )
    declared = eligible.filter(
        object_type=object_type,
        subject_ref__in=entity_subject_ref_spellings(object_type, subject_ref),
    ).exclude(current_revision_id__in=naming_any.values("id"))
    candidates = list(
        eligible.filter(current_revision_id__in=named.values("id")) | declared
    )
    if not candidates:
        return []
    payloads = dict(
        AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            id__in={projection.current_revision_id for projection in candidates},
        )
        .values_list("id", "payload")
    )
    members = [
        projection
        for projection in candidates
        if projection_page_identity(
            projection.object_type,
            projection.subject_ref,
            payloads.get(projection.current_revision_id),
        )
        == identity
    ]
    members.sort(key=lambda row: (str(row.subject_ref), str(row.publisher_key), row.id))
    return members[:WIKI_PAGE_CLAIM_LIMIT]


def _entity_page(
    context: KnowledgeRequestContext,
    *,
    using: str,
    parsed: tuple[str, str],
    subject_key: str,
    eligible,
) -> dict[str, Any]:
    object_type, subject_ref = parsed
    projections = _member_projections(
        context,
        using=using,
        eligible=eligible,
        identity=(object_type, subject_ref),
    )
    if not projections:
        raise KnowledgeNotFound("wiki subject not found")
    invalidated_revision_ids = AcceptedKnowledgeInvalidation.objects.using(
        using
    ).filter(organization_id=context.organization_id).values("revision_id")
    revision_rows = list(
        AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            _current_revision_filter(projections),
            organization_id=context.organization_id,
        )
        .exclude(id__in=invalidated_revision_ids)
        .select_related("candidate__source_revision__knowledge_object")
        .order_by("-as_of", "-id")[: WIKI_PAGE_CLAIM_LIMIT + 1]
    )
    claims_truncated = len(revision_rows) > WIKI_PAGE_CLAIM_LIMIT
    claims = [
        _claim_row(
            revision,
            claim_text=_claim_statement(revision.payload, subject_ref),
        )
        for revision in revision_rows[: WIKI_PAGE_CLAIM_LIMIT]
    ]
    newest_revision = revision_rows[0] if revision_rows else None
    as_of_values = [claim["as_of"] for claim in claims]
    return {
        "subject_key": subject_key,
        "kind": "entity",
        "identity": {
            "display_name": _display_name(
                newest_revision.payload if newest_revision else {},
                subject_ref,
                empty=entity_fallback_name(object_type, subject_ref),
            ),
            "object_type": object_type,
            "subject_ref": subject_ref,
        },
        "claims": claims,
        "claims_truncated": claims_truncated,
        "relationships": _relationships_for(
            context,
            using=using,
            eligible=eligible,
            subject_projection_ids={projection.id for projection in projections},
        ),
        "freshness": {
            "oldest_claim_as_of": min(as_of_values) if as_of_values else None,
            "newest_claim_as_of": max(as_of_values) if as_of_values else None,
            "stale_claim_types": _stale_claim_types(claims),
        },
        "contradictions_and_invalidations": _invalidation_rows(
            context, using=using, projections=projections
        ),
        "unknowns": {
            "claim_types": _unknown_claim_types(
                present={claim["claim_type"] for claim in claims}
            )
        },
    }


def _concept_page(
    context: KnowledgeRequestContext,
    *,
    using: str,
    claim_type: str,
    subject_key: str,
    eligible,
    slug_map: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    invalidated_revision_ids = AcceptedKnowledgeInvalidation.objects.using(
        using
    ).filter(organization_id=context.organization_id).values("revision_id")
    revision_rows = list(
        AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            _current_revision_filter(eligible),
            organization_id=context.organization_id,
            claim_type=claim_type,
        )
        .exclude(id__in=invalidated_revision_ids)
        .select_related("candidate__source_revision__knowledge_object", "projection")
        .order_by("-as_of", "-id")[: WIKI_PAGE_CLAIM_LIMIT + 1]
    )
    if not revision_rows:
        # A claim type whose every claim sits behind a grant the caller does
        # not hold reads exactly as a missing subject: same 404, same
        # message, no existence oracle. A claim type with no accepted claim
        # at all keeps serving the snapshot's empty page as before.
        unrestricted_rows_exist = (
            AcceptedKnowledgeRevision.objects.using(using)
            .filter(
                _current_revision_filter(_eligible_projections(context, using=using)),
                organization_id=context.organization_id,
                claim_type=claim_type,
            )
            .exclude(id__in=invalidated_revision_ids)
            .exists()
        )
        if unrestricted_rows_exist:
            raise KnowledgeNotFound("wiki subject not found")
    claims_truncated = len(revision_rows) > WIKI_PAGE_CLAIM_LIMIT
    # A concept row's subject slug follows the snapshot emission rule: the
    # unique-passed map when the entity is an admitted node, otherwise the
    # same non-sensitive rule the map applies — an entity whose identity
    # text carries a restricted claim's wording must never leak it here
    # (this row is the one slug emission that bypasses the map). The claim's
    # subject is its payload-derived page identity, so a per-field record
    # links to the subject page it belongs to, never to a record page.
    restricted_entity_keys = _restricted_entity_subject_keys(context, using=using)

    def _claim_identity(revision) -> tuple[str, str]:
        return projection_page_identity(
            revision.projection.object_type,
            revision.projection.subject_ref,
            revision.payload,
        )

    def _claim_subject_slug(revision) -> str:
        entity_key = entity_subject_key(*_claim_identity(revision))
        return (slug_map or {}).get(entity_key) or _snapshot_slug_for(
            entity_key,
            _display_name(revision.payload, _claim_identity(revision)[1]),
            restricted_entity_keys=restricted_entity_keys,
        )

    claims = [
        {
            **_claim_row(
                revision,
                claim_text=_claim_statement(revision.payload, revision.projection.subject_ref),
            ),
            "subject": entity_subject_key(*_claim_identity(revision)),
            "subject_slug": _claim_subject_slug(revision),
        }
        for revision in revision_rows[: WIKI_PAGE_CLAIM_LIMIT]
    ]
    as_of_values = [claim["as_of"] for claim in claims]
    return {
        "subject_key": subject_key,
        "kind": "concept",
        "identity": {
            "display_name": claim_type_topic_name(claim_type),
            "claim_type": claim_type,
        },
        "claims": claims,
        "claims_truncated": claims_truncated,
        "relationships": {"in": [], "out": []},
        "freshness": {
            "oldest_claim_as_of": min(as_of_values) if as_of_values else None,
            "newest_claim_as_of": max(as_of_values) if as_of_values else None,
            "stale_claim_types": _stale_claim_types(claims),
        },
        "contradictions_and_invalidations": [],
        "unknowns": {"claim_types": []},
    }


def _cluster_page(
    context: KnowledgeRequestContext,
    *,
    using: str,
    snapshot,
    object_type: str,
    subject_key: str,
) -> dict[str, Any]:
    members = (
        KnowledgeGraphNode.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            snapshot_id=snapshot.id,
            node_kind=KnowledgeGraphNode.NodeKind.ENTITY,
            cluster=object_type,
        )
        .order_by("-claim_count", "subject_key", "id")
    )
    member_counts: dict[uuid.UUID, int] | None = None
    member_names: dict[str, str] | None = None
    if _has_hidden_projections(context, using=using):
        # A cluster page is an index by object type: the same grant rule
        # applies, so only members with a readable claim appear and member
        # counts recompute from the caller's granted claims, with display
        # names re-derived from the caller's newest readable claim. The
        # cluster itself 404s for a caller who cannot read any projection it
        # folds, staying indistinguishable from the index's absence.
        counts, member_names = _readable_snapshot_view(context, using=using, snapshot=snapshot)
        cluster_node_id = (
            KnowledgeGraphNode.objects.using(using)
            .filter(
                organization_id=context.organization_id,
                snapshot_id=snapshot.id,
                subject_key=subject_key,
            )
            .values_list("id", flat=True)
            .first()
        )
        if cluster_node_id not in counts:
            raise KnowledgeNotFound("wiki subject not found")
        member_counts = {node.id: counts[node.id] for node in members if node.id in counts}
        members = members.filter(id__in=list(member_counts))
    member_rows = list(members[:WIKI_PAGE_CLAIM_LIMIT])
    member_slug_map = _subject_slug_map(context, snapshot)
    return {
        "subject_key": subject_key,
        "kind": "cluster",
        "identity": {
            "display_name": _display_name({}, object_type),
            "object_type": object_type,
        },
        "claims": [],
        "members": [
            _subject_summary(
                node,
                member_slug_map,
                claim_count=(member_counts[node.id] if member_counts is not None else None),
                display_name=(
                    (member_names or {}).get(node.subject_key) if member_names is not None else None
                ),
            )
            for node in member_rows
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


def _binding_citation(
    context: KnowledgeRequestContext,
    *,
    using: str,
    source_ref: str,
    include_object_type: bool = False,
) -> dict[str, Any]:
    """Deep link one declared binding to its source claim, or say it is declared."""

    text = str(source_ref or "")
    projection = None
    if text.startswith("entity:"):
        object_type, _, subject_ref = text[len("entity:") :].partition(":")
        if object_type and subject_ref:
            projection = (
                AcceptedKnowledgeProjection.objects.using(using)
                .filter(
                    organization_id=context.organization_id,
                    object_type=object_type,
                    subject_ref__in=entity_subject_ref_spellings(
                        object_type, subject_ref
                    ),
                    status=AcceptedKnowledgeProjection.Status.ACTIVE,
                    current_revision_id__isnull=False,
                )
                .order_by("-id")
                .first()
            )
    revision = None
    if projection is not None:
        revision = (
            AcceptedKnowledgeRevision.objects.using(using)
            .filter(
                organization_id=context.organization_id,
                id=projection.current_revision_id,
            )
            .select_related("candidate__source_revision__knowledge_object")
            .first()
        )
    else:
        try:
            revision_id = uuid.UUID(text)
        except ValueError:
            revision_id = None
        if revision_id is not None:
            revision = (
                AcceptedKnowledgeRevision.objects.using(using)
                .filter(organization_id=context.organization_id, id=revision_id)
                .select_related("candidate__source_revision__knowledge_object")
                .first()
            )
    if revision is not None and _accepted_revision_is_authorized(context, revision, projection=projection):
        citation = _citation_rows(revision)
        if include_object_type:
            citation["object_type"] = (projection or revision.projection).object_type
        return citation
    return {"source_type": "declared_reference", "locator": text, "as_of": None}


def _binding_freshness(bindings: list[dict[str, Any]]) -> dict[str, Any]:
    """Stale-source banners for a playbook page's declared bindings."""

    cutoff = timezone.now().astimezone(dt_timezone.utc).replace(tzinfo=None) - timedelta(
        days=STALE_CLAIM_DAYS
    )
    as_of_values: list[str] = []
    stale: list[str] = []
    for binding in bindings:
        raw = binding["citation"].get("as_of")
        as_of = None
        if raw:
            as_of = datetime.fromisoformat(raw)
            if timezone.is_aware(as_of):
                as_of = as_of.astimezone(dt_timezone.utc).replace(tzinfo=None)
            as_of_values.append(raw)
        freshness_min = binding.get("freshness_min")
        below_bound = False
        if freshness_min:
            bound = datetime.fromisoformat(freshness_min)
            if timezone.is_aware(bound):
                bound = bound.astimezone(dt_timezone.utc).replace(tzinfo=None)
            below_bound = as_of is not None and as_of < bound
        if (as_of is not None and as_of < cutoff) or below_bound:
            stale.append(binding["slot_key"])
    return {
        "oldest_source_as_of": min(as_of_values) if as_of_values else None,
        "newest_source_as_of": max(as_of_values) if as_of_values else None,
        "stale_slot_keys": sorted(stale),
        "stale_banner": bool(stale),
    }


def _used_by_brief_rows(
    context: KnowledgeRequestContext,
    *,
    using: str,
    playbook,
) -> list[dict[str, Any]]:
    """Current-revision briefs pinning any revision of this playbook (A1)."""

    latest = list(
        Brief.objects.using(using)
        .filter(organization_id=context.organization_id, playbook__slug=playbook.slug)
        .values("brief_ref")
        .annotate(max_revision=Max("revision"))
        .order_by("brief_ref")[:WIKI_USED_BY_BRIEF_LIMIT]
    )
    rows: list[dict[str, Any]] = []
    for item in latest:
        brief = (
            Brief.objects.using(using)
            .filter(
                organization_id=context.organization_id,
                brief_ref=item["brief_ref"],
                revision=item["max_revision"],
            )
            .select_related("playbook")
            .first()
        )
        if brief is None:
            continue
        rows.append(
            {
                "brief_ref": str(brief.brief_ref),
                "subject_slug": subject_slug_for(
                    f"motion_brief:{brief.brief_ref}", brief_display_name(brief)
                ),
                "display_name": brief_display_name(brief),
                "revision": brief.revision,
                "playbook_revision_ref": brief.playbook_revision_ref,
            }
        )
    return rows


def _playbook_page(
    context: KnowledgeRequestContext,
    *,
    using: str,
    slug: str,
    subject_key: str,
) -> dict[str, Any]:
    """Accepted-only assembly of one playbook document revision."""

    revisions = list(
        Playbook.objects.using(using)
        .filter(organization_id=context.organization_id, slug=slug)
        .order_by("-revision", "-id")[:2]
    )
    if not revisions:
        raise KnowledgeNotFound("wiki subject not found")
    current = revisions[0]
    if current.status != Playbook.Status.ACTIVE:
        raise KnowledgeNotFound("wiki subject not found")
    slot_rows = list(
        PlaybookSlot.objects.using(using)
        .filter(organization_id=context.organization_id, playbook_id=current.id)
        .order_by("key", "id")[:WIKI_PAGE_CLAIM_LIMIT]
    )
    binding_rows = list(
        PlaybookSourceBinding.objects.using(using)
        .filter(organization_id=context.organization_id, playbook_id=current.id)
        .order_by("slot_key", "id")[:WIKI_PAGE_CLAIM_LIMIT]
    )
    bindings = [
        {
            "slot_key": row.slot_key,
            "source_ref": row.source_ref,
            "selector": row.selector,
            "freshness_min": row.freshness_min.isoformat() if row.freshness_min else None,
            "citation": _binding_citation(
                context, using=using, source_ref=row.source_ref
            ),
        }
        for row in binding_rows
    ]
    return {
        "subject_key": subject_key,
        "kind": "playbook",
        "identity": {
            "display_name": current.title,
            "slug": current.slug,
            "motion_type": current.motion_type,
            "status": current.status,
            "revision": current.revision,
        },
        "slots": [
            {
                "key": row.key,
                "slot_type": row.slot_type,
                "required": row.required,
                "default_rule": row.default_rule,
                "human_description": row.human_description,
            }
            for row in slot_rows
        ],
        "bindings": bindings,
        "chain": list(current.chain or []),
        "exemplars": list(current.exemplars or [])[:MAX_EXEMPLARS],
        "used_by_brief": _used_by_brief_rows(
            context, using=using, playbook=current
        ),
        "claims": [],
        "claims_truncated": False,
        "relationships": {"in": [], "out": []},
        "freshness": _binding_freshness(bindings),
        "contradictions_and_invalidations": [],
        "unknowns": {"claim_types": []},
    }


def _motion_brief_page(
    context: KnowledgeRequestContext,
    *,
    using: str,
    brief_ref_text: str,
    subject_key: str,
) -> dict[str, Any]:
    """Accepted-only assembly of one motion-brief document revision."""

    try:
        brief_ref = uuid.UUID(str(brief_ref_text))
    except ValueError as exc:
        raise KnowledgeNotFound("wiki subject not found") from exc
    brief = (
        Brief.objects.using(using)
        .filter(organization_id=context.organization_id, brief_ref=brief_ref)
        .select_related("playbook")
        .order_by("-revision", "-id")
        .first()
    )
    if brief is None:
        raise KnowledgeNotFound("wiki subject not found")
    pinned = brief.playbook
    binding_rows = list(
        PlaybookSourceBinding.objects.using(using)
        .filter(organization_id=context.organization_id, playbook_id=pinned.id)
        .order_by("slot_key", "id")[:WIKI_PAGE_CLAIM_LIMIT]
    )
    bindings = [
        {
            "slot_key": row.slot_key,
            "source_ref": row.source_ref,
            "selector": row.selector,
            "freshness_min": row.freshness_min.isoformat() if row.freshness_min else None,
            "citation": _binding_citation(
                context, using=using, source_ref=row.source_ref
            ),
        }
        for row in binding_rows
    ]
    return {
        "subject_key": subject_key,
        "kind": "motion_brief",
        "identity": {
            "display_name": brief_display_name(brief),
            "brief_ref": str(brief.brief_ref),
            "revision": brief.revision,
            "created_by": str(brief.created_by_id) if brief.created_by_id else None,
        },
        "playbook": {
            "subject_key": f"playbook:{pinned.slug}",
            "subject_slug": subject_slug_for(f"playbook:{pinned.slug}", pinned.title),
            "slug": pinned.slug,
            "title": pinned.title,
            "revision": brief.playbook_revision_ref,
        },
        "bindings_resolved": dict(brief.bindings_resolved or {}),
        "adjustments": list(brief.adjustments or []),
        "approvals": list(brief.approvals or []),
        "claims": [],
        "claims_truncated": False,
        "relationships": {"in": [], "out": []},
        "freshness": _binding_freshness(bindings),
        "contradictions_and_invalidations": [],
        "unknowns": {"claim_types": []},
    }


def _article_backlinks(
    context: KnowledgeRequestContext,
    *,
    subject_key: str,
    offset: int,
    limit: int,
) -> dict[str, Any] | None:
    """Inbound ``[[links]]`` for an article-space page, or ``None``.

    ``None`` means the key is not an active article (the caller continues
    with governed-subject resolution, so an unknown key still 404s). Articles
    are org-scoped objects without access grants; both the target lookup and
    the scan of linking articles read only ``context.organization_id``. A page
    nothing links to returns an honest empty list, never a 404. Links resolve
    through the same canonical slug rule as the article read path.
    """

    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        target = find_active_article(context.organization_id, subject_key)
        if target is None:
            return None
        target_slug = page_slug(subject_key)
        rows: list[tuple[str, str, str]] = []
        for slug, obj in sorted(_active_article_map(context.organization_id).items()):
            if slug == target_slug:
                continue
            body = _article_body_of(obj)
            if any(
                link.target_slug == target_slug
                for link in parse_wiki_links(body, self_slug=slug)
            ):
                rows.append(
                    (article_subject_key(slug), _article_title_of(obj), slug)
                )
        window = rows[offset : offset + limit]
        has_more = len(rows) > offset + limit
        canonical_key = article_subject_key(target_slug)
        request_hash = _request_hash("wiki_backlinks", canonical_key, offset, limit)
        result = {
            "subject_key": canonical_key,
            "subject_slug": target_slug,
            "origin": "article",
            "backlinks": [
                {
                    "relationship_type": WIKI_LINK_RELATIONSHIP_TYPE,
                    "direction": "in",
                    "other_subject_key": key,
                    "other_subject_slug": slug,
                    "other_display_name": title,
                    "weight": 1,
                    "evidence_revision_id": None,
                    "origin": "article",
                }
                for key, title, slug in window
            ],
            "truncated": has_more,
            "pagination": {"offset": offset, "limit": limit, "has_more": has_more},
        }
        return _receipted_read(
            context,
            operation="wiki_backlinks",
            request_hash=request_hash,
            started=started,
            result=result,
            object_count=len(window),
        )


def wiki_backlinks(
    context: KnowledgeRequestContext,
    *,
    subject_key: str,
    offset: int = 0,
    limit: int = WIKI_BACKLINK_LIMIT,
) -> dict[str, Any]:
    """Snapshot edges first; live bounded expansion as receipted fallback.

    An active article (the same rule that serves article pages first) is
    answered from the article link graph instead.
    """

    _validate_context(context, write=False)
    offset, limit = _bounded_page(offset, limit, WIKI_BACKLINK_LIMIT)
    article = _article_backlinks(
        context, subject_key=subject_key, offset=offset, limit=limit
    )
    if article is not None:
        return article
    snapshot = _require_snapshot(context)
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        # Addressing, the node lookup and the slug map read KnowledgeGraphNode
        # on this alias; issued outside the bound atomic they matched zero rows
        # under a role without BYPASSRLS and the subject 404'd silently.
        subject_key = _address_subject(context, snapshot, subject_key)
        request_hash = _request_hash("wiki_backlinks", subject_key, offset, limit)
        started = time.monotonic()
        node = _snapshot_node_by_subject_key(context, snapshot, subject_key)
        slug_map = _subject_slug_map(context, snapshot)
        readable_counts: dict[uuid.UUID, int] | None = None
        readable_names: dict[str, str] | None = None
        if _has_hidden_projections(context, using=knowledge_alias):
            # Backlinks obey the same subject visibility as the page read: a
            # subject the caller cannot read is the same 404 a missing
            # subject gives, so this read is never an existence oracle for
            # restricted content. Partner and subject display names
            # re-derive from the caller's newest readable claim, so a
            # restricted newest claim cannot surface its text as a label.
            readable_counts, readable_names = _readable_snapshot_view(
                context, using=knowledge_alias, snapshot=snapshot
            )
            if node.id not in readable_counts:
                raise KnowledgeNotFound("wiki subject not found")
        edges = KnowledgeGraphEdge.objects.using(knowledge_alias).filter(
            organization_id=context.organization_id,
            snapshot_id=snapshot.id,
        )
        if readable_counts is not None:
            # A partner reachable only through restricted projections never
            # appears — not its key, its slug or its name. The filter runs
            # before the window so pagination counts readable rows only.
            readable_ids = list(readable_counts)
            edges = edges.filter(
                Q(source_node_id=node.id, target_node_id__in=readable_ids)
                | Q(target_node_id=node.id, source_node_id__in=readable_ids)
            )
        else:
            edges = edges.filter(Q(source_node_id=node.id) | Q(target_node_id=node.id))
        # Snapshot-edge existence is judged independently of the page window so
        # an offset past the last edge still serves an empty snapshot page
        # instead of discarding pagination for a live-expand fallback.
        snapshot_has_edges = edges.exists()
        edge_rows = list(
            edges.select_related("source_node", "target_node").order_by(
                "relationship_type", "source_node_id", "target_node_id", "id"
            )[offset : offset + limit + 1]
        )
    has_more = len(edge_rows) > limit
    subject_display_name = (
        (readable_names or {}).get(subject_key) or node.display_name
        if readable_names is not None
        else node.display_name
    )
    if snapshot_has_edges:

        def _backlink_row(edge) -> dict[str, Any]:
            other = edge.target_node if edge.source_node_id == node.id else edge.source_node
            other_name = (
                (readable_names or {}).get(other.subject_key) or other.display_name
                if readable_names is not None
                else other.display_name
            )
            return {
                "relationship_type": edge.relationship_type,
                "direction": "out" if edge.source_node_id == node.id else "in",
                "other_subject_key": other.subject_key,
                "other_subject_slug": slug_map.get(other.subject_key)
                or subject_slug_for(other.subject_key, other_name),
                "other_display_name": _related_display_name(other_name),
                "weight": edge.weight,
                "evidence_revision_id": (
                    str(edge.evidence_revision_ref)
                    if edge.evidence_revision_ref
                    else None
                ),
                "origin": "snapshot",
            }

        backlinks = [_backlink_row(edge) for edge in edge_rows[:limit]]
        result = {
            "subject_key": subject_key,
            "subject_slug": slug_map.get(subject_key)
            or subject_slug_for(subject_key, subject_display_name),
            "origin": "snapshot",
            "backlinks": backlinks,
            "truncated": has_more,
            "pagination": {"offset": offset, "limit": limit, "has_more": has_more},
        }
        return _receipted_read(
            context,
            operation="wiki_backlinks",
            request_hash=request_hash,
            started=started,
            result=result,
            object_count=len(backlinks),
        )

    # The snapshot carries no edges for this subject: fall back to the live
    # bounded expand service, whose own budget receipt covers the read.
    kind, parsed = _parse_subject_key(subject_key)
    if kind != "entity":
        result = {
            "subject_key": subject_key,
            "subject_slug": slug_map.get(subject_key)
            or subject_slug_for(subject_key, subject_display_name),
            "origin": "snapshot",
            "backlinks": [],
            "truncated": False,
            "pagination": {"offset": offset, "limit": limit, "has_more": False},
        }
        return _receipted_read(
            context,
            operation="wiki_backlinks",
            request_hash=request_hash,
            started=started,
            result=result,
            object_count=0,
        )
    object_type, subject_ref = parsed
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        # The live fallback expands from a granted projection, so a subject
        # whose newest projection is restricted still expands for a caller
        # who holds a granted one (the subject-readability gate above already
        # 404s subjects with nothing readable). Membership is payload-derived,
        # through the same ``_member_projections`` resolver the wiki page and
        # index use: a per-field fact record declares a ``company_research``
        # identity while its payload names the ``company`` page, so matching
        # the declared pair alone 404s a readable subject with no stored graph
        # edges.
        members = _member_projections(
            context,
            using=knowledge_alias,
            eligible=_granted_projections(context, using=knowledge_alias),
            identity=(object_type, subject_ref),
        )
        projection_id = max(members, key=lambda projection: projection.id).id if members else None
    if projection_id is None:
        raise KnowledgeNotFound("accepted projection not found")
    expansion = expand(
        context,
        projection_id=projection_id,
        max_depth=1,
        max_objects=min(limit, 50),
    )
    # The expand service records its own budget receipt for this request_id;
    # wrapping another receipt under the same request_id would collide in the
    # receipt store's idempotency check. The expansion receipt IS the read
    # receipt for this fallback read.
    return {
        "subject_key": subject_key,
        "subject_slug": slug_map.get(subject_key)
        or subject_slug_for(subject_key, subject_display_name),
        "origin": "live_expand",
        "backlinks": [],
        "expansion": {
            "objects": expansion.get("objects", []),
            "relationships": expansion.get("relationships", []),
        },
        "expansion_receipt": expansion.get("receipt"),
        "receipt": expansion.get("receipt"),
        "pagination": {"offset": offset, "limit": limit, "has_more": False},
    }


def graph_neighborhood(
    context: KnowledgeRequestContext,
    *,
    node_id: str,
    depth: int = NEIGHBORHOOD_MAX_DEPTH,
    node_cap: int = NEIGHBORHOOD_NODE_CAP,
) -> dict[str, Any]:
    """Bounded depth<=2 neighborhood of one snapshot node."""

    _validate_context(context, write=False)
    depth = int(depth)
    if not 1 <= depth <= NEIGHBORHOOD_MAX_DEPTH:
        raise KnowledgeServiceError(
            f"neighborhood depth must be between 1 and {NEIGHBORHOOD_MAX_DEPTH}"
        )
    node_cap = int(node_cap)
    if not 1 <= node_cap <= NEIGHBORHOOD_NODE_CAP:
        raise KnowledgeServiceError(
            f"neighborhood node cap must be between 1 and {NEIGHBORHOOD_NODE_CAP}"
        )
    try:
        root_id = uuid.UUID(str(node_id))
    except (TypeError, ValueError) as exc:
        raise KnowledgeNotFound("graph node not found") from exc
    request_hash = _request_hash("graph_neighborhood", str(root_id), depth, node_cap)
    started = time.monotonic()
    snapshot = _require_snapshot(context)
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        readable_counts: dict[uuid.UUID, int] | None = None
        readable_names: dict[str, str] | None = None
        if _has_hidden_projections(context, using=knowledge_alias):
            # The neighborhood obeys the same node visibility as the wiki
            # reads: an unreadable root is the same 404 a missing id gives,
            # so this read is never an existence oracle for restricted
            # content, and an unreadable node never enters a ring, an edge,
            # the cap or the truncated flag.
            readable_counts, readable_names = _readable_snapshot_view(
                context, using=knowledge_alias, snapshot=snapshot
            )
        root = (
            KnowledgeGraphNode.objects.using(knowledge_alias)
            .filter(
                organization_id=context.organization_id,
                snapshot_id=snapshot.id,
                id=root_id,
            )
            .first()
        )
        if root is None or (readable_counts is not None and root.id not in readable_counts):
            raise KnowledgeNotFound("graph node not found")
        edges = KnowledgeGraphEdge.objects.using(knowledge_alias).filter(
            organization_id=context.organization_id,
            snapshot_id=snapshot.id,
        )
        if readable_counts is not None:
            # A partner reachable only through restricted projections never
            # appears — the filter runs before the window, so admission, the
            # node cap and the truncated flag count readable nodes only.
            readable_ids = list(readable_counts)
            edges = edges.filter(
                source_node_id__in=readable_ids,
                target_node_id__in=readable_ids,
            )
        root_candidates = list(
            edges.filter(Q(source_node_id=root.id) | Q(target_node_id=root.id))
            .select_related("source_node", "target_node")
            .order_by("relationship_type", "source_node_id", "target_node_id", "id")[: node_cap + 1]
        )
        # One walk, one kept-edge list: admission and serialization are the
        # same step, so a node can only ever be admitted through an edge that
        # is kept in the same iteration. The root counts inside the cap.
        seen: set[uuid.UUID] = {root.id}
        first_ring: list = []
        second_ring: list = []
        kept_edges: list = []
        seen_edge_ids: set[uuid.UUID] = set()
        truncated = len(root_candidates) > node_cap

        def walk(candidates) -> None:
            nonlocal truncated
            for edge in candidates:
                if edge.id in seen_edge_ids:
                    continue
                source_admitted = edge.source_node_id in seen
                target_admitted = edge.target_node_id in seen
                if not source_admitted and not target_admitted:
                    continue
                if source_admitted != target_admitted:
                    other = (
                        edge.target_node if source_admitted else edge.source_node
                    )
                    if len(seen) >= node_cap:
                        truncated = True
                        continue
                    seen.add(other.id)
                    if edge.source_node_id == root.id or edge.target_node_id == root.id:
                        first_ring.append(other)
                    else:
                        second_ring.append(other)
                seen_edge_ids.add(edge.id)
                kept_edges.append(edge)

        walk(root_candidates)
        if depth > 1 and first_ring:
            ring_candidates = list(
                edges.filter(
                    Q(source_node_id__in=[node.id for node in first_ring])
                    | Q(target_node_id__in=[node.id for node in first_ring])
                )
                .select_related("source_node", "target_node")
                .order_by("relationship_type", "source_node_id", "target_node_id", "id")[
                    : node_cap + 1
                ]
            )
            truncated = truncated or len(ring_candidates) > node_cap
            walk(ring_candidates)
        # The slug map reads KnowledgeGraphNode on this alias; issued after the
        # bound atomic closed it returned an empty map under a role without
        # BYPASSRLS, silently flattening every neighborhood node slug.
        neighborhood_slug_map = _subject_slug_map(context, snapshot)

    def node_summary(node) -> dict[str, Any]:
        """One neighborhood row; counts and labels re-derive from the
        caller's granted claims, never the org-wide snapshot build."""

        return _subject_summary(
            node,
            neighborhood_slug_map,
            claim_count=(readable_counts[node.id] if readable_counts is not None else None),
            display_name=(
                readable_names.get(node.subject_key) if readable_names is not None else None
            ),
        )

    def node_display_name(node) -> str:
        return (
            readable_names.get(node.subject_key) or node.display_name
            if readable_names is not None
            else node.display_name
        )

    serialized_edges = [
        {
            "source": edge.source_node.subject_key,
            "target": edge.target_node.subject_key,
            "source_subject_slug": neighborhood_slug_map.get(edge.source_node.subject_key)
            or subject_slug_for(edge.source_node.subject_key, node_display_name(edge.source_node)),
            "target_subject_slug": neighborhood_slug_map.get(edge.target_node.subject_key)
            or subject_slug_for(edge.target_node.subject_key, node_display_name(edge.target_node)),
            "relationship_type": edge.relationship_type,
            "weight": edge.weight,
        }
        for edge in kept_edges
    ]
    result = {
        "snapshot_id": str(snapshot.id),
        "root": node_summary(root),
        "neighborhood": {
            "depth": depth,
            "nodes": [node_summary(node) for node in [root, *first_ring, *second_ring]],
            "edges": serialized_edges,
            "truncated": truncated,
        },
    }
    return _receipted_read(
        context,
        operation="graph_neighborhood",
        request_hash=request_hash,
        started=started,
        result=result,
        object_count=len(first_ring) + len(second_ring) + 1,
    )


def propose_correction(
    context: KnowledgeRequestContext,
    *,
    subject_key: str,
    note: str,
    flagged_claim: str = "",
) -> dict[str, Any]:
    """Route a human correction into the existing candidate review queue.

    Never writes knowledge: publish creates governed intake evidence for the
    report, compile builds a non-activating candidate reviewers see. Authority
    and admission paths are untouched (D26).
    """

    _validate_context(context, write=True)
    correction_note = _normalize(str(note or ""), "note", max_length=CORRECTION_NOTE_LIMIT)
    flagged = str(flagged_claim or "").strip()[:CORRECTION_NOTE_LIMIT]
    if not correction_note:
        raise KnowledgeServiceError("correction note must not be empty")
    snapshot = _require_snapshot(context)
    knowledge_alias = current_tenant_db_alias()
    # This entry point has no enclosing read atomic: addressing and the node
    # lookup read KnowledgeGraphNode on this alias, so they get their OWN bound
    # transaction.  Unbound they matched zero rows under a role without
    # BYPASSRLS and every correction was rejected as "wiki subject not found".
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        subject_key = _address_subject(context, snapshot, subject_key)
        _snapshot_node_by_subject_key(context, snapshot, subject_key)
    intake_context = replace(context, request_id=f"{context.request_id}:correction-intake")
    intake = publish(
        intake_context,
        provider_key=CORRECTION_PROVIDER_KEY,
        object_type="wiki_correction",
        source_ref=subject_key,
        payload={
            "subject_key": subject_key,
            "note": correction_note,
            "flagged_claim": flagged,
        },
        observed_at=timezone.now(),
        idempotency_key=str(uuid.uuid4()),
    )

    def compiler(request: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "claim_type": CORRECTION_CLAIM_TYPE,
            "subject_ref": subject_key,
            "payload": {
                "subject_key": subject_key,
                "correction_note": correction_note,
                "flagged_claim": flagged,
            },
            "epistemic_class": CORRECTION_EPISTEMIC_CLASS,
            "derivation": {"rule": "operator_reported_correction"},
        }

    candidate = compile_candidate(
        replace(context, request_id=f"{context.request_id}:correction-compile"),
        source_revision_id=intake["revision_id"],
        compiler_key=CORRECTION_COMPILER_KEY,
        compiler_version="v1",
        compiler_kind="deterministic",
        compiler=compiler,
        idempotency_key=str(uuid.uuid4()),
    )
    return {
        "subject_key": subject_key,
        "correction_revision_id": intake["revision_id"],
        "candidate_id": candidate["candidate_id"],
        "candidate": candidate,
    }


__all__ = [
    "CORRECTION_CLAIM_TYPE",
    "CORRECTION_PROVIDER_KEY",
    "NEIGHBORHOOD_MAX_DEPTH",
    "NEIGHBORHOOD_NODE_CAP",
    "STALE_CLAIM_DAYS",
    "WIKI_BACKLINK_LIMIT",
    "WIKI_INDEX_PAGE_LIMIT",
    "WIKI_PAGE_CLAIM_LIMIT",
    "graph_neighborhood",
    "propose_correction",
    "subject_slug_for",
    "wiki_backlinks",
    "wiki_index",
    "wiki_page",
]
