"""One bounded aggregate graph read: labels and adjacency, never bodies or claims.

``docs/2026-09-19-brain-org-knowledge-wiki-design-v2-reference-annex.md`` (W1) asks for
one aggregated graph read returning ``{nodes, edges}`` in a single payload with filters
(``node_type``, ``edge_type``, ``is_active``, ``updated_since``) and hard caps, newest
first. Per-resource pagination cannot render a graph; a bounded payload can. The client's
cursor-paged walk stays for progressive enrichment, but the first paint comes from this
read, so a large library never blocks the canvas.

The read is built from the accepted knowledge projections and their typed relationships
-- the same admission authority the nightly snapshot uses -- and it answers in a fixed
number of statements:

1. one bounded relationship page (``LIMIT edge cap + 1``) over the organization's
   relationships, newest first, with no endpoint predicate,
2. one bounded eligibility read for those rows' endpoint pages, by id,
3. one bounded fill page for the newest pages that are not edge endpoints
   (``LIMIT remainder + 1``; it also runs with a remainder of zero, as a one-row probe),
4. one bulk payload fetch for the selected projections' current revisions,
5. one bounded edge page among the selected pages (``LIMIT edge cap + 1``),
6. at most two counts, and only when a cap actually bit.

The relationship page comes first on purpose. Selecting pages first and then looking for
edges between them draws nothing whenever the newest pages connect only to older ones,
which is the normal shape of a library whose newest records are facts about
long-established entities. The newest edges name the pages this paint cannot omit; their
endpoints are promoted into the payload ahead of the fill, so an edge in that page is
painted whenever both of its ends fit the node budget, instead of being discarded with a
page window that omitted one of them. The node cap cannot hide all of them either: if
promoting endpoints by recency would leave every candidate edge one end short, the newest
complete edge keeps its two pages and the oldest promoted pages give up their slots.

The endpoint predicate is applied to the named endpoints (step 2), never as a join inside
the relationship statement (step 1). That is a plan-stability requirement, not a style
choice: a relationship statement that joins the admission predicate inline invites a
nested-loop plan which re-scans the page and revision tables once per relationship row
whenever the planner's relationship estimate is stale. Measured on a freshly seeded
1 700-page library before autovacuum had analysed it: the inline-join form exceeded a
90-second statement timeout, while the same predicate evaluated against the 500 named
endpoint ids took 0.02 s.

Nothing here walks a page, verifies a claim, reads a content window or follows an edge
frontier. Statement count is therefore independent of how many pages the organization
holds: 50 pages and 21 658 pages cost the same.

The opt-in folded read (``fold=bulk``, :func:`_folded_preview`) keeps that property and
trades a different cost for a graph that says something. A first paint of a bulk import is
the import -- one hub with 5 657 leaves -- so a displayed kind of more than
:data:`GRAPH_FOLD_AT` pages is drawn as ONE group carrying its true page count, native
pages are budgeted ahead of projections, and a relationship into a folded population
becomes one edge carrying its true weight. "Native" is one predicate there
(:func:`native_graph_pages`): an accepted page that MIRRORS an accepted document
(``source_projection_id`` set) and an ``index``/``outcome`` page are not native, because
the projection side already draws the document they mirror. Its statements are the default list with its
one bounded native page read replaced by two (typed pages first, then the rest), plus the
projection and native censuses, and its edge list comes from one aggregate instead of one
bounded page. The aggregate is the one place
this module examines more rows than a cap: a true weight has to count every row behind it,
so its row work scales with the relationships that touch a drawn page or sit inside a
folded population, while its grouped answer stays small. Measured against the unfolded
read on the same library in the slice that introduced it.

:func:`page_neighbors` is the same edge read narrowed to one page: "which pages does
this one connect to?". A page that states a count ("Tracked companies: 66") must be
able to enumerate the members behind it, and the library-wide preview cannot answer
for a page whose edges fall outside its newest-first window. It shares this module's
admission authority (:func:`_eligible_projections`), its identity rule
(:func:`projection_page_identity`), its naming rule (:func:`_display_name`) and its
grant predicate -- one edge read, two scopes, never a second copy.

Two supported page identities answer that read. An accepted projection page is the
original scope: its edges are the accepted relationships, both directions. A native
Brain page (``brain:<page id>``) is a page in its own right with its own authority --
the reader serves it from the Brain tables rather than from an accepted projection --
and its edges are the links its own text states. :func:`_native_page_neighbors` answers
that second identity from the same rules, so a page the reader opens never asks for its
neighborhood and is answered with a 404 for a page it can read.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Annotated, ClassVar, Literal

from django.db import transaction
from django.db.models import (
    Case,
    Count as RowCount,
    F,
    Func,
    IntegerField,
    OuterRef,
    Q,
    QuerySet,
    Sum,
    TextField,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast, Length
from django.utils import timezone
from pydantic import Field

from tenancy.connection_manager import current_tenant_db_alias

from . import wiki_catalog_contracts as wire
from ._wiki_catalog_documents import native_library, root
from .business_pages import PAGE_CATALOG, page_group
from .identity_key import annotate_identity
from ._wiki_catalog_identity_refs import semantic_key
from ._wiki_catalog_queries import scoped
from ._wiki_catalog_sources import (
    SCAN_BUDGET,
    TEXT_BYTES,
    Budget,
    Selector,
    SourceSlice,
    VerificationProgress,
    VerifiedPage,
    digest,
    read_leg,
)
from ._wiki_catalog_windows import verify_page
from .brain_links import BRAIN_KEY_PREFIX
from .brain_ontology import accepted_roles
from .wiki_catalog import CatalogChanged
from .effect_ledger import NON_KNOWLEDGE_CLAIM_TYPES
from .graph_snapshot import (
    _display_name,
    _eligible_projections,
    entity_fallback_name,
    entity_subject_key,
    projection_page_identity,
)
from .models import (
    AcceptedKnowledgeIdentityKey,
    AcceptedKnowledgeInvalidation,
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRelationship,
    AcceptedKnowledgeRevision,
    BrainClaim,
    BrainLink,
    BrainPage,
)
from .services import (
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _validate_context,
)
from .wiki_catalog_links import LinkState, next_mention, target_key

#: Hard caps for one bounded preview. Constants, not configuration: the annex names them
#: so the payload stays small enough to draw immediately, and so no organization can raise
#: the ceiling past what a single paint can hold.
GRAPH_PREVIEW_NODE_CAP = 500
GRAPH_PREVIEW_EDGE_CAP = 2000

#: The fold threshold of the opt-in folded read. A displayed kind with MORE pages than
#: this is drawn as ONE group instead of its members: a bulk import (a TAM of companies)
#: would otherwise take the whole node budget and paint a star that says nothing. Below
#: the threshold the read draws pages individually, so a client bundle (211 pages, the
#: largest type 30) folds nothing at all.
GRAPH_FOLD_AT = 100

#: The closed ``fold`` values. ``none`` is the default and answers the payload this read
#: has always answered; ``bulk`` is the opt-in folded read. An unknown value is refused
#: rather than silently treated as ``none``: a caller that asked to fold and was answered
#: an unfolded star would be reading a lie about the graph.
FOLD_VALUES: tuple[str, ...] = ("none", "bulk")

#: The kind a page reports when its identity names no type at all. One constant, so a
#: node, a group and an edge marker never disagree about what "no kind" is called.
UNCLASSIFIED_KIND = "unclassified"

#: Connected pages one page-scoped read returns by default, and the hard ceiling. A page
#: holds a bounded neighborhood; the default covers every page seen so far (a state's 66
#: tracked companies, a company's cities, a concept's documents), and the ceiling keeps
#: one pathological hub from turning the answer into a library read.
DEFAULT_PAGE_NEIGHBOR_LIMIT = 100
GRAPH_PAGE_NEIGHBOR_CAP = 200

#: The relationship kind a native page's own text states into another native page. A
#: native mention carries no accepted relationship type -- the reader's library edge
#: records ``None`` for ``origin="native_mention"`` -- so the page read and this read
#: call it what it is, and a surface groups it under one heading.
NATIVE_MENTION_KIND = "mentions"

#: Bounds on the material one native page's neighborhood may examine. ``limit`` bounds
#: the rows a reader draws; these bound the work behind them, so a page that states
#: thousands of links cannot turn one bounded read into a library scan. A page over any of
#: them is refused with a message that says so, rather than answered with a short list
#: that would read as its whole neighborhood.
NATIVE_MENTION_CAP = GRAPH_PAGE_NEIGHBOR_CAP * 2
NATIVE_BODY_BYTES = 256 * 1024
NATIVE_BODY_CHARS = 256 * 1024
NATIVE_CLAIM_CAP = 500
NATIVE_CLAIM_BYTES = 256 * 1024
NATIVE_CLAIM_CHARS = 256 * 1024
# A depth-2 native neighborhood verifies the root, walks its mentions, verifies distinct
# targets, and walks each first-hop native neighbor's mentions. Each native verification
# hashes + compares the page text (~3x bytes) while ``native_hash`` reserves
# ``TEXT_BLOCK * 6`` (96 KiB) per block. Keep one finite, non-replenished budget sized
# for a bounded neighborhood rather than a single cursor-paged page read.
NATIVE_NEIGHBOR_TEXT_BYTES = 2 * 1024 * 1024
NATIVE_NEIGHBOR_ROW_BUDGET = 4000

Count = Annotated[int, Field(ge=0, strict=True)]
Flag = Annotated[bool, Field(strict=True)]
Key = Annotated[str, Field(min_length=1, max_length=700)]


class GraphPreviewNode(wire.Closed):
    """One drawn node: its subject key, its group and its title. No body, no claim."""

    id: Key
    kind: wire.Text
    label: wire.Text
    #: Accepted, current roles of a native organization page. Absent for every other node.
    roles: list[wire.Text] | None = None
    #: The Brain page group of a typed native page. Absent for every other node; ``kind``
    #: keeps the raw page type, so a reader can still name the type itself.
    group: wire.PageGroup | None = None
    omit_when_none: ClassVar[tuple[str, ...]] = ("roles", "group")


class GraphPreviewEdge(wire.Closed):
    """One drawn edge: source key, target key and relationship type. No evidence.

    ``weight`` counts the rows this edge aggregates. A folded read replaces every member
    of a folded population with that population's group id, so the row that remains
    stands for all of them and says how many: a group joined to a hub by 5,657 claims is
    ONE edge of weight 5,657, not 5,657 edges. It is omitted when the edge stands for a
    single row, so an unfolded pair keeps the bytes it always had.
    """

    src: Key
    dst: Key
    kind: wire.Text
    #: The accepted core predicate of a typed native link. Absent for an untyped mention.
    predicate: wire.Text | None = None
    weight: Annotated[int, Field(ge=1, strict=True)] | None = None
    omit_when_none: ClassVar[tuple[str, ...]] = ("predicate", "weight")


class GraphPreviewGroup(wire.Closed):
    """One folded population: the pages one drawn bubble stands for.

    ``count`` is the TRUE number of pages in the population, never the number of rows the
    payload happened to read. ``kind`` is the displayed kind (a projection's identity
    kind, a native page's page type) and ``page_group`` is the six-group key of a typed
    native page, exactly as a node reports them, so a surface colors and labels a group
    the same way it labels one of its members.
    """

    id: Key
    store: Literal["projection", "native"]
    kind: wire.Text
    count: Count
    page_group: wire.PageGroup | None = None
    omit_when_none: ClassVar[tuple[str, ...]] = ("page_group",)


class GraphPreviewCaps(wire.Closed):
    nodes: Count
    edges: Count


class GraphPreviewCoverage(wire.Closed):
    """What this payload holds, and what it admits it could not hold.

    ``node_total`` and ``edge_total`` are set only when the payload is short of its
    population, so an untruncated preview never pays for a count it does not need. In the
    unfolded read they count candidate projections and relationships, which is the
    population its caps measure.

    A folded read makes them add up: ``node_count`` is the pages
    drawn individually, ``grouped_count`` is the pages a group bubble stands for, and
    ``node_total`` is the true total across BOTH stores -- eligible projection pages plus
    accepted native pages -- whenever the read is truncated or a group exists. Before
    folding it counted projection rows and added native pages only when it happened to
    draw one, so the denominator silently left out a library that had none drawn.
    """

    node_count: Count
    edge_count: Count
    node_total: Count | None = None
    edge_total: Count | None = None
    truncated: Flag
    #: The pages folded into ``groups``. Absent when nothing was folded, so an unfolded
    #: read keeps every byte it answered before the fold existed.
    grouped_count: Count | None = None
    omit_when_none: ClassVar[tuple[str, ...]] = ("grouped_count",)


class GraphPreview(wire.Closed):
    scope: Literal["accepted"] = "accepted"
    nodes: list[GraphPreviewNode]
    edges: list[GraphPreviewEdge]
    caps: GraphPreviewCaps
    coverage: GraphPreviewCoverage
    #: The folded populations this payload stands for, one entry each. Absent when
    #: nothing was folded.
    groups: list[GraphPreviewGroup] | None = None
    omit_when_none: ClassVar[tuple[str, ...]] = ("groups",)


class PageNeighbor(wire.Closed):
    """One page this page connects to: its identity, its label and the relationship kind.

    ``id`` is the neighbor's graph identity (``entity:<kind>:<leaf>``), the same address
    ``GraphPreviewNode.id`` carries and the same one a page can be opened by, so a
    rendered row is a link and never a bare count.
    """

    id: Key
    kind: wire.Text
    label: wire.Text
    relationship: wire.Text
    direction: Literal["outgoing", "incoming"]
    #: The page this row was reached through at depth 2, and its label. Null at depth 1.
    #: A reader that could not say "via Fargo, ND-MN" would be showing a company as if
    #: the state recorded it directly, which is not what the library holds.
    via: Key | None = None
    via_label: wire.Text | None = None


class PageNeighborCoverage(wire.Closed):
    """What this page-scoped answer holds, and what it admits it could not hold.

    ``relationship_total`` is set only when the cap bit, so an untruncated page never
    pays for a count it does not need. ``rows`` counts the rows this payload carries --
    one per (page, relationship kind, direction) -- and is exactly what a surface may
    render; ``relationships`` counts the edges those rows were drawn from. They differ
    when one page is reached by more than one projection, and a surface that printed
    ``rows`` as a page count would be stating a number it cannot back.

    ``directions`` states which half of the adjacency this answer could enumerate.
    ``both`` is an accepted projection page: its incident relationships are rows, so
    inbound and outbound are both counted. ``outgoing`` is a native page: its links live
    in its own text, and there is no reverse index over body text, so this read enumerates
    what that page states and not what states it. A surface says so, because a row count
    beside a heading implies a whole neighborhood, and silence there would be a claim this
    read cannot back.
    """

    rows: Count
    relationships: Count
    relationship_total: Count | None = None
    truncated: Flag
    directions: Literal["both", "outgoing"] = "both"


class PageNeighborCaps(wire.Closed):
    neighbors: Count


class PageNeighbors(wire.Closed):
    scope: Literal["accepted"] = "accepted"
    #: How many hops this answer followed: 1 is the page's own edges, 2 adds the edges
    #: of those neighbors (the entities behind a count that names no direct edge).
    depth: Literal[1, 2] = 1
    page: GraphPreviewNode
    neighbors: list[PageNeighbor]
    coverage: PageNeighborCoverage
    caps: PageNeighborCaps


def _visible_projections(context: KnowledgeRequestContext, queryset):
    """The grant predicate every bounded read shares, in one place.

    An access-restricted claim must not surface as a title to an actor without its
    grants, exactly as ``claim_rows`` refuses it on the paged read. It is one query
    predicate, so applying it to a page's endpoints never turns into a read per member.
    """

    return queryset.filter(
        Q(required_access_grants=[])
        | Q(required_access_grants__contained_by=list(context.access_grants))
    )


def _bounded_projections(
    context: KnowledgeRequestContext,
    *,
    using: str,
    is_active: bool,
    node_type: str,
    updated_since: datetime | None,
):
    """The capped node population: the one admission authority, narrowed by filters."""

    queryset = _visible_projections(
        context, _eligible_projections(context, using=using, active_only=is_active)
    )
    if node_type:
        queryset = queryset.filter(object_type=node_type)
    if updated_since is not None:
        queryset = queryset.filter(updated_at__gte=updated_since)
    return queryset.order_by("-updated_at", "-id")


def _folded_eligible_projections(
    context: KnowledgeRequestContext,
    *,
    using: str,
    is_active: bool,
    node_type: str,
    updated_since: datetime | None,
):
    """Eligible projections for the folded read, covered by ``ok_projection_active_scope_idx``."""

    if not is_active or updated_since is not None:
        return _bounded_projections(
            context,
            using=using,
            is_active=is_active,
            node_type=node_type,
            updated_since=updated_since,
        )
    effect_record_revision_ids = (
        AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            claim_type__in=sorted(NON_KNOWLEDGE_CLAIM_TYPES),
        )
        .order_by()
        .values("id")
    )
    invalidated_revision_ids = (
        AcceptedKnowledgeInvalidation.objects.using(using)
        .filter(organization_id=context.organization_id)
        .order_by()
        .values("revision_id")
    )
    queryset = (
        AcceptedKnowledgeProjection.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            status=AcceptedKnowledgeProjection.Status.ACTIVE,
            current_revision_id__isnull=False,
        )
        .exclude(current_revision_id__in=effect_record_revision_ids)
        .exclude(current_revision_id__in=invalidated_revision_ids)
    )
    queryset = _visible_projections(context, queryset)
    if node_type:
        queryset = queryset.filter(object_type=node_type)
    else:
        queryset = queryset.exclude(object_type__in=("brain_page", "brain_claim"))
    return queryset.order_by("-updated_at", "-id")


def _bounded_relationships(
    context: KnowledgeRequestContext,
    *,
    using: str,
    node_ids: list[uuid.UUID],
    edge_type: str,
):
    """The capped edge population among the selected nodes, newest first."""

    queryset = AcceptedKnowledgeRelationship.objects.using(using).filter(
        organization_id=context.organization_id,
        source_projection_id__in=node_ids,
        target_projection_id__in=node_ids,
    )
    if edge_type:
        queryset = queryset.filter(relationship_type=edge_type)
    return queryset.order_by("-created_at", "-id")


def _newest_relationships(
    context: KnowledgeRequestContext,
    *,
    using: str,
    edge_type: str,
):
    """The newest relationship rows in the organization, newest first.

    No endpoint predicate: this is one index-ordered page with no join, so its plan and
    its cost do not depend on how accurately the planner estimates the page, revision or
    relationship tables. The caller decides which of the page's endpoints this actor may
    draw (:func:`graph_preview`), which keeps that predicate a bounded id lookup instead
    of a per-row join.

    The page is what bounds the candidate edges. A relationship older than every row here
    is not a candidate for choosing pages, exactly as a page older than the node cap is
    not a candidate for filling it -- a first paint is a newest-first window, and the
    payload reports truncation rather than pretending the window is the library.
    """

    queryset = AcceptedKnowledgeRelationship.objects.using(using).filter(
        organization_id=context.organization_id,
    )
    if edge_type:
        queryset = queryset.filter(relationship_type=edge_type)
    return queryset.order_by("-created_at", "-id")


def _node_rows(
    projections: list[tuple[uuid.UUID, str, str, uuid.UUID | None]],
    payloads: dict[uuid.UUID, object],
) -> tuple[dict[uuid.UUID, GraphPreviewNode], bool]:
    """Map projection rows onto unique page nodes, in newest-first order.

    Several projections can be members of one page (a per-field fact record renders under
    the subject its payload names), so the first row for a page key wins and the rest
    collapse onto it. Collapsing never invents a node and never hides a page the capped
    projection page did not select.
    """

    nodes: dict[uuid.UUID, GraphPreviewNode] = {}
    seen: set[str] = set()
    for projection_id, object_type, subject_ref, revision_id in projections:
        payload = payloads.get(revision_id) if revision_id is not None else None
        identity = projection_page_identity(object_type, subject_ref, payload)
        key = entity_subject_key(*identity)
        if key in seen:
            continue
        seen.add(key)
        nodes[projection_id] = GraphPreviewNode(
            id=key,
            kind=str(identity[0] or "") or UNCLASSIFIED_KIND,
            label=_display_name(payload, entity_fallback_name(*identity)),
        )
    return nodes, len(nodes) < len(projections)


def graph_preview(
    context: KnowledgeRequestContext,
    *,
    node_type: str = "",
    edge_type: str = "",
    is_active: bool = True,
    updated_since: datetime | None = None,
    fold: str = "none",
) -> GraphPreview:
    """The organization's accepted graph, bounded, in one payload.

    ``node_type`` filters the projection's object type and ``edge_type`` the relationship
    type; ``is_active`` keeps only active projections when true (the accepted graph's
    normal shape) and widens to retracted or invalidated ones when false; ``updated_since``
    keeps projections touched at or after that instant.

    ``fold`` is the opt-in folded read. ``none`` -- the default, and every call that
    predates the parameter -- answers the payload this read has always answered, byte for
    byte. ``bulk`` draws a displayed kind of more than :data:`GRAPH_FOLD_AT` pages as ONE
    group instead of its members and keeps native pages in the node budget ahead of
    projections (:func:`_folded_preview`). An unknown value is refused: a caller that
    asked to fold and was answered an unfolded star would read a lie about its library.

    The newest relationships choose the pages. The endpoints of that bounded edge page
    are admitted first -- the ones this caller may draw, newest first -- the newest pages
    that are not endpoints fill the remaining node budget, and the drawn edge page is
    then taken only between selected pages, so a relationship to a page outside the
    payload never renders as a dangling edge. An edge in that page is painted whenever
    both of its ends are drawable and fit the node budget -- including when a
    page-count-first window would have kept the newest pages and dropped the older page
    the edge connects to, which is how a library whose newest pages connect only to older
    ones used to paint zero edges. If the endpoint promotion would fit no edge at all, the
    newest complete edge keeps its two pages and the oldest promoted page gives up its
    slot.
    """

    _validate_context(context, write=False)
    if fold not in FOLD_VALUES:
        raise KnowledgeServiceError("Invalid fold")
    if updated_since is not None and (
        not isinstance(updated_since, datetime) or timezone.is_naive(updated_since)
    ):
        raise KnowledgeServiceError("updated_since must be a timezone-aware datetime")
    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        _bind_database_scope(context, using=using)
        if fold == "bulk":
            return _folded_preview(
                context,
                using=using,
                node_type=node_type,
                edge_type=edge_type,
                is_active=is_active,
                updated_since=updated_since,
            )
        return _accepted_preview(
            context,
            using=using,
            node_type=node_type,
            edge_type=edge_type,
            is_active=is_active,
            updated_since=updated_since,
        )


def _select_projection_rows(
    context: KnowledgeRequestContext,
    *,
    using: str,
    projections: QuerySet,
    node_room: int,
    edge_type: str,
) -> tuple[list[tuple[uuid.UUID, str, str, uuid.UUID | None]], dict[uuid.UUID, object], bool]:
    """Which projection pages one paint draws, and whether it left one out.

    The newest relationships name the pages this paint cannot omit. Their endpoints are
    promoted ahead of the fill, newest first. When the promoted endpoints alone overrun
    the node budget, recency keeps the newest pages -- but a budget spent that way can
    leave every candidate edge with one end outside the payload, which is the zero-edge
    paint this read exists to prevent. The newest complete edge is then reserved in place
    of the oldest promoted pages, so a candidate edge whose endpoints this caller may
    draw is never hidden entirely by the node cap.

    The fill is the newest pages that are not edge endpoints. It runs even with no
    remainder, as a one-row probe, so a budget spent exactly by endpoints still learns
    whether the library holds pages it could not draw. ``node_room`` is the budget the
    caller has left; the payload's own order is still newest first, with the database's
    tie-break kept.

    One read is shared by both previews -- the default one, whose budget is the whole
    node cap, and the folded one, whose budget is what the native pages left over -- so
    page selection has one implementation and two callers, never a second copy that could
    drift.
    """

    candidate_rows = list(
        _newest_relationships(context, using=using, edge_type=edge_type).values_list(
            "source_projection_id", "target_projection_id", "relationship_type"
        )[: GRAPH_PREVIEW_EDGE_CAP + 1]
    )
    candidate_rows = candidate_rows[:GRAPH_PREVIEW_EDGE_CAP]
    candidate_ids = {row[0] for row in candidate_rows} | {
        row[1] for row in candidate_rows
    }
    # Which of those endpoints this caller may draw, with the rows that name them. One
    # bounded id list: the admission predicate is evaluated for the named candidates,
    # never joined into the relationship page.
    endpoint_rows = (
        list(
            projections.filter(id__in=candidate_ids).values_list(
                "id", "object_type", "subject_ref", "current_revision_id", "updated_at"
            )
        )
        if candidate_ids
        else []
    )
    drawable_ids = {row[0] for row in endpoint_rows}
    nodes_truncated = len(endpoint_rows) > node_room
    promoted_rows = endpoint_rows[:node_room]
    promoted_ids = {row[0] for row in promoted_rows}
    if (
        node_room >= 2
        and candidate_rows
        and not any(
            source in promoted_ids and target in promoted_ids
            for source, target, _relationship in candidate_rows
        )
    ):
        reserved = next(
            (
                {source, target}
                for source, target, _relationship in candidate_rows
                if source in drawable_ids and target in drawable_ids
            ),
            set(),
        )
        if reserved:
            nodes_truncated = True
            promoted_rows = [
                row for row in promoted_rows if row[0] not in reserved
            ][: node_room - len(reserved)] + [
                row for row in endpoint_rows if row[0] in reserved
            ]
            promoted_ids = {row[0] for row in promoted_rows}
    # A budget of zero or one cannot hold the two pages a reserved edge needs: the
    # remainder is clamped rather than sliced negatively, so a paint whose native pages
    # filled the cap answers an empty projection list instead of refusing the request.
    remaining = max(node_room - len(promoted_rows), 0)
    fill_rows = list(
        projections.exclude(id__in=promoted_ids).values_list(
            "id", "object_type", "subject_ref", "current_revision_id", "updated_at"
        )[: remaining + 1]
    )
    nodes_truncated = nodes_truncated or len(fill_rows) > remaining
    fill_rows = fill_rows[:remaining]
    selected_rows = sorted(
        promoted_rows + fill_rows, key=lambda row: (row[4], row[0].int), reverse=True
    )
    projection_rows = [row[:4] for row in selected_rows]
    revision_ids = {row[3] for row in projection_rows if row[3] is not None}
    payloads = (
        {
            revision_id: payload
            for revision_id, payload in AcceptedKnowledgeRevision.objects.using(using)
            .filter(organization_id=context.organization_id, id__in=revision_ids)
            .order_by()
            .values_list("id", "payload")
        }
        if revision_ids
        else {}
    )
    return projection_rows, payloads, nodes_truncated


def _accepted_preview(
    context: KnowledgeRequestContext,
    *,
    using: str,
    node_type: str,
    edge_type: str,
    is_active: bool,
    updated_since: datetime | None,
) -> GraphPreview:
    """The payload this read has always answered: every page individually drawn."""

    projections_queryset = _bounded_projections(
        context,
        using=using,
        is_active=is_active,
        node_type=node_type,
        updated_since=updated_since,
    )
    projection_rows, payloads, nodes_truncated = _select_projection_rows(
        context,
        using=using,
        projections=projections_queryset,
        node_room=GRAPH_PREVIEW_NODE_CAP,
        edge_type=edge_type,
    )
    node_by_projection, _ = _node_rows(projection_rows, payloads)
    node_ids = list(node_by_projection)
    relationship_rows = (
        list(
            _bounded_relationships(
                context, using=using, node_ids=node_ids, edge_type=edge_type
            ).values_list(
                "source_projection_id", "target_projection_id", "relationship_type"
            )[: GRAPH_PREVIEW_EDGE_CAP + 1]
        )
        if node_ids
        else []
    )
    edges_truncated = len(relationship_rows) > GRAPH_PREVIEW_EDGE_CAP
    relationship_rows = relationship_rows[:GRAPH_PREVIEW_EDGE_CAP]

    edges: list[GraphPreviewEdge] = []
    seen_edges: set[tuple[str, str, str]] = set()
    for source_id, target_id, relationship_type in relationship_rows:
        source = node_by_projection.get(source_id)
        target = node_by_projection.get(target_id)
        if source is None or target is None:
            continue
        identity = (source.id, target.id, relationship_type)
        if identity in seen_edges:
            continue
        seen_edges.add(identity)
        edges.append(
            GraphPreviewEdge(src=source.id, dst=target.id, kind=relationship_type)
        )

    native_pages = 0
    if not node_type and not edge_type and is_active and updated_since is None:
        native_nodes, native_edges, native_truncated = _native_page_graph(
            context,
            node_room=GRAPH_PREVIEW_NODE_CAP - len(node_by_projection),
            edge_room=GRAPH_PREVIEW_EDGE_CAP - len(edges),
        )
        native_pages = len(native_nodes)
        nodes_truncated = nodes_truncated or native_truncated
        edges.extend(native_edges)
    else:
        native_nodes = []

    truncated = nodes_truncated or edges_truncated
    node_total = projections_queryset.count() if nodes_truncated else None
    if node_total is not None and native_nodes:
        node_total += (
            BrainPage.objects.for_organization(context.organization_id)
            .filter(status=BrainPage.Status.ACCEPTED)
            .count()
        )
    edge_total = (
        _bounded_relationships(
            context, using=using, node_ids=node_ids, edge_type=edge_type
        ).count()
        if edges_truncated
        else None
    )
    return GraphPreview(
        nodes=[*node_by_projection.values(), *native_nodes],
        edges=edges,
        caps=GraphPreviewCaps(nodes=GRAPH_PREVIEW_NODE_CAP, edges=GRAPH_PREVIEW_EDGE_CAP),
        coverage=GraphPreviewCoverage(
            node_count=len(node_by_projection) + native_pages,
            edge_count=len(edges),
            node_total=node_total,
            edge_total=edge_total,
            truncated=truncated,
        ),
    )


_IDENTITY_PREFIX_RE = re.compile(r"^(entity:[^:]+:)+")


def _projection_subquery(context: KnowledgeRequestContext, *, using: str) -> QuerySet:
    """One projection row by the revision that names it, for the identity expression."""

    return AcceptedKnowledgeProjection.objects.using(using).filter(
        organization_id=context.organization_id, id=OuterRef("projection_id")
    )


def _identity_census(
    context: KnowledgeRequestContext, *, using: str, eligible: QuerySet
) -> tuple[dict[str, int], dict[str, list[uuid.UUID]]]:
    """Pages per identity kind and, per kind, the projections that are one of them.

    ``identity_key.annotate_identity`` is the pinned SQL form of
    ``graph_snapshot.projection_page_identity``, so the kind this census reports is the
    kind ``_node_rows`` renders a node with -- ``company``, ``concept``,
    ``source_document`` -- and never the provider's own ``object_type`` label (which is a
    publisher key such as ``<client>_document``, not something a reader should see).

    Two statements, and it answers both questions the folded read needs: the page count per
    kind (``len({key})``, so a page made of many member projections is one population
    member) and the member projections of a folded population, which the edge aggregate
    receives as ids. That is deliberate: the aggregate must never join the admission
    predicate into a relationship statement, and naming members by ids also keeps the
    identity expression evaluated once per request instead of once per aggregate clause.

    The population is derived from the same rows it counts, so no auxiliary index can be
    missing and silently undercount it.
    """

    projection_rows = list(
        eligible.order_by().values_list(
            "id", "object_type", "subject_ref", "current_revision_id"
        )
    )
    revision_ids = [row[3] for row in projection_rows if row[3] is not None]
    payload_subjects: dict[uuid.UUID, tuple[str | None, str | None]] = {}
    for rev_id, t_json, i_json, st, sid in (
        AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            id__in=revision_ids[:2000],
        )
        .order_by()
        .annotate(
            _type_json=Func(
                KeyTransform("subject_type", "payload"),
                function="jsonb_typeof",
                output_field=TextField(),
            ),
            _id_json=Func(
                KeyTransform("subject_id", "payload"),
                function="jsonb_typeof",
                output_field=TextField(),
            ),
            _st=KeyTextTransform("subject_type", "payload"),
            _sid=KeyTextTransform("subject_id", "payload"),
        )
        .values_list("id", "_type_json", "_id_json", "_st", "_sid")
    ):
        if t_json == "string" and i_json == "string":
            payload_subjects[rev_id] = (st, sid)
    pages: dict[str, int] = {}
    keys: dict[str, set[str]] = {}
    members: dict[str, list[uuid.UUID]] = {}
    for projection_id, object_type, subject_ref, revision_id in projection_rows:
        st_sid = payload_subjects.get(revision_id)
        st = st_sid[0].strip() if st_sid and st_sid[0] else ""
        sid = st_sid[1].strip() if st_sid and st_sid[1] else ""
        if st and sid:
            kind, raw_leaf = st, sid
        else:
            kind = str(object_type or "").strip()
            raw_leaf = str(subject_ref or "").strip()
        leaf = _IDENTITY_PREFIX_RE.sub("", raw_leaf)
        key = f"entity:{kind}:{leaf}"
        if key not in keys.setdefault(kind, set()):
            keys[kind].add(key)
            pages[kind] = len(keys[kind])
        members.setdefault(kind, []).append(projection_id)
    return pages, members


#: The native page types no read counts or draws as knowledge: ``index`` is navigation and
#: ``outcome`` records a run. The catalog's own native phase excludes the same two.
NATIVE_GRAPH_EXCLUDED_PAGE_TYPES: tuple[str, ...] = ("index", "outcome")


def native_graph_pages(context: KnowledgeRequestContext) -> QuerySet:
    """The pages the library counts as NATIVE: one predicate, every native reader.

    A SOURCE-BACKED accepted page (``source_projection_id`` set) MIRRORS an
    accepted-knowledge document the projection store already draws, so counting it as
    native counts one document twice -- and drawing it as a folded population paints a
    library of mirrors as its own knowledge. Before extraction into binah, staging release
    28723d055f6 showed a 16,664-page ``group:native:concept`` beside a ``node_total`` that already held
    the 16,658 documents. ``index`` is navigation and ``outcome`` records a run, so neither
    is a page of knowledge.

    Three authorities already state this set and none of them exports it:
    ``library_candidates._count_native`` (the coverage the Library reports: accepted,
    ``source_projection_id__isnull=True``, ``index``/``outcome`` excluded),
    ``wiki_catalog.authorized_library_empty`` (the same predicate, and it says why: rank-2
    verification rejects a source-backed page) and ``brain_reads`` (which names the mirrors
    by ``source_projection_id__isnull=False``). So it is written ONCE here and every folded
    native read calls it -- the census, both native node reads, and every native link
    aggregate, where a link counts only when BOTH ends are native. A parity test pins this
    predicate's page set against ``library_candidates.coverage()`` on one fixture, so the
    graph and the number a reader is shown cannot drift apart again.

    The unfolded default read keeps its own, looser predicate (``_native_page_graph`` and
    ``_accepted_preview``'s native total): that response is the one this route has always
    answered, and its four pinned golden library shapes hold no mirror and no
    ``index``/``outcome`` page, so narrowing it is a separate, recorded decision (D47),
    never something this helper silently rewrites.
    """

    return (
        BrainPage.objects.for_organization(context.organization_id)
        .filter(status=BrainPage.Status.ACCEPTED, source_projection_id__isnull=True)
        .exclude(page_type__in=NATIVE_GRAPH_EXCLUDED_PAGE_TYPES)
    )


def _native_census(context: KnowledgeRequestContext) -> dict[str, int]:
    """Native pages per page type, in one statement: the native populations."""

    return dict(
        native_graph_pages(context)
        .values("page_type")
        .annotate(pages=RowCount("id"))
        .values_list("page_type", "pages")
    )


def _folded_populations(folded: dict[str, int]) -> dict[str, list[str]]:
    """The displayed kind of each folded population, and the raw kinds it stands for.

    ``_node_rows`` renders a page whose identity names no type at all as
    :data:`UNCLASSIFIED_KIND`, so the raw ``""`` kind and a literal ``"unclassified"`` are
    ONE population on the wire: two groups with one id would be two answers to one
    question. The raw kinds are kept beside the display kind because the membership reads
    filter on the stored value.
    """

    counts: dict[str, int] = {}
    raw_kinds: dict[str, list[str]] = {}
    for kind, count in folded.items():
        display = kind or UNCLASSIFIED_KIND
        counts[display] = counts.get(display, 0) + count
        raw_kinds.setdefault(display, []).append(kind)
    # The threshold is applied to the population a reader is shown, after the merge: a
    # display kind split across two raw spellings is ONE population, so its members must
    # not be drawn one by one while its sibling spelling folds.
    return {
        display: raw_kinds[display]
        for display, total in counts.items()
        if total > GRAPH_FOLD_AT
    }


def _folded_groups(
    folded_projections: dict[str, int], folded_native: dict[str, int]
) -> list[GraphPreviewGroup]:
    """One group per folded population, in a deterministic order, with the true count."""

    groups = [
        GraphPreviewGroup(
            id=f"group:projection:{kind}",
            store="projection",
            kind=kind,
            count=sum(folded_projections[raw] for raw in raw_kinds),
        )
        for kind, raw_kinds in sorted(_folded_populations(folded_projections).items())
    ]
    groups.extend(
        GraphPreviewGroup(
            id=f"group:native:{kind}",
            store="native",
            kind=kind,
            count=sum(folded_native[raw] for raw in raw_kinds),
            page_group=None if kind == UNCLASSIFIED_KIND else page_group(kind),
        )
        for kind, raw_kinds in sorted(_folded_populations(folded_native).items())
    )
    return groups


def _folded_edge_marker(side: str, members: dict[str, list[uuid.UUID]]):
    """How one edge endpoint is drawn: a group id for a folded population, else its page.

    A folded endpoint is replaced by its group id in the aggregate itself, so ONE grouped
    row per (drawn endpoint, group, relationship kind) comes back and its count is the
    true weight. Doing this in Python after grouping by projection id would have to read
    one row per member of every folded population -- a library-sized answer dressed as an
    aggregate.

    With nothing folded there is no ``CASE`` at all: the marker is the projection id, the
    statement is the same statement, and the read spends the same statements as it does on
    a library that folds.
    """

    whens = [
        When(**{f"{side}_projection_id__in": member_ids}, then=Value(group_id))
        for group_id, member_ids in members.items()
    ]
    marker = Cast(F(f"{side}_projection_id"), output_field=TextField())
    return Case(*whens, default=marker, output_field=TextField()) if whens else marker


def _folded_edges(
    context: KnowledgeRequestContext,
    *,
    using: str,
    drawn: dict[uuid.UUID, GraphPreviewNode],
    members: dict[str, list[uuid.UUID]],
    edge_type: str,
) -> tuple[list[GraphPreviewEdge], bool, int | None]:
    """Every drawn edge in ONE aggregate, with folded populations already collapsed."""

    drawn_ids = list(drawn)
    relationships = AcceptedKnowledgeRelationship.objects.using(using).filter(
        organization_id=context.organization_id
    )
    if edge_type:
        relationships = relationships.filter(relationship_type=edge_type)
    group_ids = set(members)
    drawn_marker = {str(projection_id): node.id for projection_id, node in drawn.items()}
    buckets: dict[tuple[str, str, str], int] = {}
    total_folded_members = sum(len(member_ids) for member_ids in members.values())
    if total_folded_members > 5000:
        member_to_group = {
            str(pid): group_id
            for group_id, member_ids in members.items()
            for pid in member_ids
        }
        if len(members) <= 1:
            rel_rows = (
                relationships.filter(
                    Q(source_projection_id__in=drawn_ids)
                    | Q(target_projection_id__in=drawn_ids)
                ).values_list(
                    "source_projection_id", "target_projection_id", "relationship_type"
                )
                if drawn_ids
                else ()
            )
        else:
            rel_rows = relationships.values_list(
                "source_projection_id", "target_projection_id", "relationship_type"
            )
        for src_pid, dst_pid, relationship_type in rel_rows:
            s_key = str(src_pid)
            d_key = str(dst_pid)
            source = member_to_group.get(s_key) or drawn_marker.get(s_key)
            target = member_to_group.get(d_key) or drawn_marker.get(d_key)
            if source is None or target is None or source == target:
                continue
            if len(members) <= 1 and source in group_ids and target in group_ids:
                continue
            buckets[(source, target, relationship_type)] = (
                buckets.get((source, target, relationship_type), 0) + 1
            )
    else:
        incident = Q(source_projection_id__in=drawn_ids) | Q(
            target_projection_id__in=drawn_ids
        )
        if len(members) > 1:
            folded_ids = [member for member_ids in members.values() for member in member_ids]
            incident |= Q(source_projection_id__in=folded_ids) & Q(
                target_projection_id__in=folded_ids
            )
        grouped = (
            relationships.filter(incident)
            .annotate(
                src_marker=_folded_edge_marker("source", members),
                dst_marker=_folded_edge_marker("target", members),
            )
            .values_list("src_marker", "dst_marker", "relationship_type")
            .annotate(rows=RowCount("id"))
        )
        for src_marker, dst_marker, relationship_type, weight in grouped:
            source = src_marker if src_marker in group_ids else drawn_marker.get(src_marker)
            target = dst_marker if dst_marker in group_ids else drawn_marker.get(dst_marker)
            if source is None or target is None or source == target:
                continue
            buckets[(source, target, relationship_type)] = (
                buckets.get((source, target, relationship_type), 0) + int(weight)
            )
    ordered = sorted(buckets.items(), key=lambda item: (-item[1], item[0]))
    edges = [
        GraphPreviewEdge(
            src=source,
            dst=target,
            kind=relationship_type,
            weight=weight if weight > 1 else None,
        )
        for (source, target, relationship_type), weight in ordered[:GRAPH_PREVIEW_EDGE_CAP]
    ]
    return edges, len(ordered) > GRAPH_PREVIEW_EDGE_CAP, len(ordered)


def _folded_native_nodes(
    context: KnowledgeRequestContext, *, folded: dict[str, str], node_room: int
) -> tuple[list[GraphPreviewNode], list[uuid.UUID], bool]:
    """Native pages for the folded read: the typed ones first, then everything else.

    A typed page is the knowledge the Brain was written to hold, so it is drawn before any
    projection page and is never starved by a bulk import. Two bounded reads -- the 27
    catalog types, then the rest -- each at ``LIMIT room + 1`` so a budget that bites is
    reported rather than guessed. A folded native population's members are not drawn
    individually: they are one group.

    Only :func:`native_graph_pages` are native. A source-backed mirror, an ``index`` and an
    ``outcome`` page are not drawn here because the census does not count them either: a
    node the denominator omits would be a page hidden without a group to explain it.
    """

    accepted = native_graph_pages(context)
    if folded:
        accepted = accepted.exclude(page_type__in=list(folded))
    typed = list(
        accepted.filter(page_type__in=list(PAGE_CATALOG))
        .order_by("-as_of", "id")
        .values_list("id", "page_type", "title", "roles")[: node_room + 1]
    )
    truncated = len(typed) > node_room
    typed = typed[:node_room]
    remaining = node_room - len(typed)
    other = list(
        accepted.exclude(page_type__in=list(PAGE_CATALOG))
        .order_by("-as_of", "id")
        .values_list("id", "page_type", "title", "roles")[: remaining + 1]
    )
    truncated = truncated or len(other) > remaining
    other = other[:remaining]
    pages = typed + other
    nodes = [
        GraphPreviewNode(
            id=f"{BRAIN_KEY_PREFIX}{page_id}",
            kind=str(page_type or "") or UNCLASSIFIED_KIND,
            label=title or "Untitled",
            roles=accepted_roles(roles) if roles is not None else None,
            group=page_group(page_type),
        )
        for page_id, page_type, title, roles in pages
    ]
    return nodes, [page_id for page_id, _kind, _title, _roles in pages], truncated


def _folded_native_edges(
    context: KnowledgeRequestContext,
    *,
    folded: dict[str, str],
    drawn_ids: list[uuid.UUID],
    edge_room: int,
) -> tuple[list[GraphPreviewEdge], bool]:
    """Links between a drawn native page and a folded native population, aggregated.

    Two aggregates, one per direction, mirroring the pair of reads the unfolded link page
    takes: a folded population of 5 657 pages that all name one drawn page is ONE edge of
    weight 5 657. An aggregated link carries no ``predicate``: it stands for rows that may
    disagree, and one row's typed predicate would then be the claim of all of them.

    A link whose BOTH ends are folded populations is drawn as a group-to-group edge, from a
    third aggregate that runs only when more than one native population folded -- a page in
    one folded type linking a page in another is a population-level fact, and two bubbles
    with no edge between them would read as two unrelated silos. It runs even when no native
    page was drawn individually, which is exactly the state where every accepted native type
    folded. A link inside ONE folded population is not drawn: its two ends are the same
    bubble, exactly as a page-level self-edge is dropped.

    ``folded`` maps each folded raw page type to the population a reader sees, so a kind
    spelled two ways is one bubble here as it is everywhere else. Every endpoint is a page
    :func:`native_graph_pages` counts: a link to a source-backed mirror, or from one, is not
    a native link at all. The result is bounded by ``edge_room`` and says whether the cap
    bit, so the payload can never carry more edges than its own cap.
    """

    if not folded or edge_room <= 0:
        return [], False
    # The members are the pages the census counted as native, never every accepted page of
    # that type: a source-backed mirror is not a population member, so a link from a drawn
    # page to one is a dangling edge rather than weight on a bubble of documents the
    # projection store already paints.
    folded_ids = native_graph_pages(context).filter(
        page_type__in=list(folded)
    ).values("id")
    live = (
        BrainLink.objects.for_organization(context.organization_id)
        # A retracted or superseded link says the relationship is not true: no edge.
        .exclude(status__in=("retracted", "superseded"))
    )
    buckets: dict[tuple[str, str], int] = {}
    outgoing = (
        live.filter(source_page_id__in=folded_ids, target_page_id__in=drawn_ids)
        .values_list("source_page__page_type", "target_page_id")
        .annotate(rows=RowCount("id"))
    )
    for page_type, target_id, rows in outgoing:
        source = f"group:native:{folded.get(page_type) or UNCLASSIFIED_KIND}"
        target = f"{BRAIN_KEY_PREFIX}{target_id}"
        buckets[(source, target)] = buckets.get((source, target), 0) + int(rows)
    incoming = (
        live.filter(source_page_id__in=drawn_ids, target_page_id__in=folded_ids)
        .values_list("source_page_id", "target_page__page_type")
        .annotate(rows=RowCount("id"))
    )
    for source_id, page_type, rows in incoming:
        source = f"{BRAIN_KEY_PREFIX}{source_id}"
        target = f"group:native:{folded.get(page_type) or UNCLASSIFIED_KIND}"
        buckets[(source, target)] = buckets.get((source, target), 0) + int(rows)
    # A link between two folded populations is a population-level fact. One aggregate, only
    # when more than one population folded; a link inside ONE population is a self-edge and
    # is not drawn.
    if len(folded) > 1:
        inside = (
            live.filter(source_page_id__in=folded_ids, target_page_id__in=folded_ids)
            .values_list("source_page__page_type", "target_page__page_type")
            .annotate(rows=RowCount("id"))
        )
        for source_type, target_type, rows in inside:
            source_group = folded.get(source_type) or UNCLASSIFIED_KIND
            target_group = folded.get(target_type) or UNCLASSIFIED_KIND
            if source_group == target_group:
                continue
            edge = (f"group:native:{source_group}", f"group:native:{target_group}")
            buckets[edge] = buckets.get(edge, 0) + int(rows)
    ordered = sorted(buckets.items(), key=lambda item: (-item[1], item[0]))
    edges = [
        GraphPreviewEdge(
            src=source,
            dst=target,
            kind="page_mention",
            weight=weight if weight > 1 else None,
        )
        for (source, target), weight in ordered[:edge_room]
    ]
    return edges, len(ordered) > edge_room


def _folded_preview(
    context: KnowledgeRequestContext,
    *,
    using: str,
    node_type: str,
    edge_type: str,
    is_active: bool,
    updated_since: datetime | None,
) -> GraphPreview:
    """The whole-library paint: fold the bulk, draw the knowledge.

    A first paint that draws every page individually is a paint of whatever was imported
    last. A bulk TAM import hands this read 5 657 company pages and ONE hub concept; the
    node cap spends itself on the star and every typed Brain page -- the knowledge the
    library exists to hold -- goes undrawn, because it used to be served from the budget
    the projections left over. So a displayed kind of more than :data:`GRAPH_FOLD_AT`
    pages is drawn as one group with its TRUE page count, native pages are budgeted
    first, and a relationship into a folded population becomes one weighted edge.

    Net three statements more than the unfolded read on a projection-only library, and no
    statement more as the library grows: the projection census and the native census,
    plus two bounded native page reads where the unfolded read takes one. The drawn-edge
    page is replaced by one aggregate -- the same single statement -- and a folded native
    population costs two more, one aggregate per direction, conditional on a population
    having folded and never on how many pages it holds. Totals come from the census, so a
    truncated folded read pays no additional count.

    A filter narrows both stores: ``node_type``/``edge_type``/``updated_since`` keep the
    native store out of the answer entirely, exactly as the unfolded read does, and
    ``node_total`` is then the filtered projection population.
    """

    eligible = _folded_eligible_projections(
        context,
        using=using,
        is_active=is_active,
        node_type=node_type,
        updated_since=updated_since,
    )
    native_scope = not node_type and not edge_type and is_active and updated_since is None
    projection_pages, projection_members = _identity_census(
        context, using=using, eligible=eligible
    )
    native_pages = _native_census(context) if native_scope else {}
    # Every fold decision is made from the WHOLE census, inside ``_folded_populations``:
    # the threshold belongs to the population a reader is shown, after the raw spellings of
    # one kind are merged. Filtering the census here first is how a kind spelled two ways
    # could half-fold.
    groups = _folded_groups(projection_pages, native_pages)
    folded_native = {
        raw: display
        for display, raw_kinds in _folded_populations(native_pages).items()
        for raw in raw_kinds
    }
    # The same merge decides the groups and the member ids, so a group and the members its
    # edges aggregate are always the same population.
    members = {
        f"group:projection:{display}": [
            projection_id
            for raw in raw_kinds
            for projection_id in projection_members.get(raw, [])
        ]
        for display, raw_kinds in _folded_populations(projection_pages).items()
    }
    native_nodes: list[GraphPreviewNode] = []
    native_ids: list[uuid.UUID] = []
    native_truncated = False
    if native_scope:
        native_nodes, native_ids, native_truncated = _folded_native_nodes(
            context, folded=folded_native, node_room=GRAPH_PREVIEW_NODE_CAP
        )
    drawn_projections = eligible
    if members:
        # The folded populations are drawn as groups, so their members are not individual
        # pages: keeping only the unfolded census members avoids a 76k-element exclusion
        # list and avoids re-evaluating the eligibility subquery over folded rows.
        folded_raw_kinds = {
            raw
            for raw_kinds in _folded_populations(projection_pages).values()
            for raw in raw_kinds
        }
        unfolded_ids = [
            projection_id
            for raw, pids in projection_members.items()
            if raw not in folded_raw_kinds
            for projection_id in pids
        ]
        drawn_projections = AcceptedKnowledgeProjection.objects.using(using).filter(
            organization_id=context.organization_id,
            id__in=unfolded_ids[:10000],
        ).order_by("-updated_at", "-id")
    projection_rows, payloads, nodes_truncated = _select_projection_rows(
        context,
        using=using,
        projections=drawn_projections,
        node_room=GRAPH_PREVIEW_NODE_CAP - len(native_nodes),
        edge_type=edge_type,
    )
    node_by_projection, _ = _node_rows(projection_rows, payloads)
    edges, aggregated_truncated, edge_total = _folded_edges(
        context,
        using=using,
        drawn=node_by_projection,
        members=members,
        edge_type=edge_type,
    )
    edges_truncated = aggregated_truncated
    if native_scope:
        native_edges, native_edges_truncated = _native_links(
            context,
            ids=native_ids,
            edge_room=GRAPH_PREVIEW_EDGE_CAP - len(edges),
        )
        edges_truncated = edges_truncated or native_edges_truncated
        edges.extend(native_edges)
        folded_native_edges, folded_native_truncated = _folded_native_edges(
            context,
            folded=folded_native,
            drawn_ids=native_ids,
            edge_room=GRAPH_PREVIEW_EDGE_CAP - len(edges),
        )
        edges_truncated = edges_truncated or folded_native_truncated
        edges.extend(folded_native_edges)
    truncated = nodes_truncated or native_truncated or edges_truncated
    # ``edge_total`` is the projection aggregate's own candidate count, so it is published
    # only when THAT count is what overflowed. A payload whose edge list is short because
    # the bounded native link page bit says so with ``truncated`` and publishes no total,
    # rather than publishing a number smaller than the edges it just drew.
    edge_total = edge_total if aggregated_truncated else None
    grouped_count = sum(group.count for group in groups) or None
    node_total = (
        sum(projection_pages.values()) + sum(native_pages.values())
        if truncated or groups
        else None
    )
    return GraphPreview(
        nodes=[*node_by_projection.values(), *native_nodes],
        edges=edges,
        caps=GraphPreviewCaps(nodes=GRAPH_PREVIEW_NODE_CAP, edges=GRAPH_PREVIEW_EDGE_CAP),
        coverage=GraphPreviewCoverage(
            node_count=len(node_by_projection) + len(native_nodes),
            edge_count=len(edges),
            node_total=node_total,
            edge_total=edge_total if edges_truncated else None,
            truncated=truncated,
            grouped_count=grouped_count,
        ),
        groups=groups or None,
    )


def _native_page_graph(
    context: KnowledgeRequestContext, *, node_room: int, edge_room: int
) -> tuple[list[GraphPreviewNode], list[GraphPreviewEdge], bool]:
    """Accepted native Brain pages and their stored wikilinks, in two statements.

    The projection read above never sees a native page, so a library written through the
    Brain (notes, accepted proposals, dreaming output) would be missing from the canvas.
    Nodes are the accepted pages (newest first); edges are the ``BrainLink`` rows whose
    two ends are both drawn. Both reads are bounded by what room the preview has left.
    """

    pages = list(
        BrainPage.objects.for_organization(context.organization_id)
        .filter(status=BrainPage.Status.ACCEPTED)
        .order_by("-as_of", "id")
        .values_list("id", "page_type", "title", "roles")[: node_room + 1]
    )
    truncated = len(pages) > node_room
    pages = pages[:node_room]
    nodes = [
        GraphPreviewNode(
            id=f"{BRAIN_KEY_PREFIX}{page_id}",
            kind=str(page_type or "") or UNCLASSIFIED_KIND,
            label=title or "Untitled",
            roles=accepted_roles(roles) if roles is not None else None,
            group=page_group(page_type),
        )
        for page_id, page_type, title, roles in pages
    ]
    ids = [page_id for page_id, _kind, _title, _roles in pages]
    edges, edges_truncated = _native_links(context, ids=ids, edge_room=edge_room)
    return nodes, edges, truncated or edges_truncated


def _native_links(
    context: KnowledgeRequestContext, *, ids: list[uuid.UUID], edge_room: int
) -> tuple[list[GraphPreviewEdge], bool]:
    """The stored wikilinks whose two ends are both drawn, in one bounded read.

    One statement at ``LIMIT room + 1``. A link whose ends are not both in the payload is
    not drawn -- a dangling edge is not a neighbourhood -- and a retracted or superseded
    link says the relationship is not true, so it draws nothing. Only an accepted, not
    ended, typed link names its predicate on the wire. Shared by the unfolded native read
    and the folded one, so a native edge has one implementation.
    """

    edges: list[GraphPreviewEdge] = []
    if not ids or edge_room <= 0:
        return edges, False
    seen: set[tuple[uuid.UUID, uuid.UUID]] = set()
    links = (
        BrainLink.objects.for_organization(context.organization_id)
        .filter(source_page_id__in=ids, target_page_id__in=ids)
        # A retracted or superseded link says the relationship is not true: no edge.
        .exclude(status__in=("retracted", "superseded"))
        .order_by("source_page_id", "target_page_id")
        .values_list("source_page_id", "target_page_id", "predicate", "status", "valid_to")[
            : edge_room + 1
        ]
    )
    link_now = timezone.now()
    for source_id, target_id, predicate, link_status, valid_to in links:
        if source_id == target_id or (source_id, target_id) in seen:
            continue
        seen.add((source_id, target_id))
        edges.append(
            GraphPreviewEdge(
                src=f"{BRAIN_KEY_PREFIX}{source_id}",
                dst=f"{BRAIN_KEY_PREFIX}{target_id}",
                kind="page_mention",
                # Only an accepted, not ended, typed link names its predicate on the wire.
                predicate=(
                    predicate
                    if predicate
                    and link_status == "accepted"
                    and (valid_to is None or valid_to > link_now)
                    else None
                ),
            )
        )
    if len(edges) > edge_room:
        return edges[:edge_room], True
    return edges, False


def _page_projections(
    context: KnowledgeRequestContext,
    *,
    using: str,
    key: str,
):
    """The projections that make up one page, found by its stored identity key.

    ``AcceptedKnowledgeIdentityKey`` carries one insert-only row per accepted revision
    and is indexed on ``(organization, identity_key, revision)``, so "the members of this
    page" is an equality lookup rather than a scan that derives every page's identity
    first. The result is still narrowed by the admission authority and the grant
    predicate, so this read admits exactly what the preview does.
    """

    revisions = (
        AcceptedKnowledgeIdentityKey.objects.using(using)
        .filter(organization_id=context.organization_id, identity_key=key)
        .values("revision_id")
    )
    return (
        _visible_projections(context, _eligible_projections(context, using=using))
        .filter(current_revision_id__in=revisions)
        # The representative member is the one the preview names the page with, so a
        # page never carries two titles depending on which row Postgres happened to
        # return first.
        .order_by("-updated_at", "-id")
    )


def _neighbor_pages(
    projection_rows: list[tuple[uuid.UUID, str, str, uuid.UUID | None]],
    payloads: dict[uuid.UUID, object],
) -> dict[uuid.UUID, GraphPreviewNode]:
    """Each endpoint projection's page, kept per projection rather than collapsed.

    ``_node_rows`` collapses duplicate pages for a node list; an edge read cannot, or
    every member claim of one page would lose its edges. Identity and naming stay the
    same rules, applied once per row.
    """

    pages: dict[uuid.UUID, GraphPreviewNode] = {}
    for projection_id, object_type, subject_ref, revision_id in projection_rows:
        payload = payloads.get(revision_id) if revision_id is not None else None
        identity = projection_page_identity(object_type, subject_ref, payload)
        pages[projection_id] = GraphPreviewNode(
            id=entity_subject_key(*identity),
            kind=str(identity[0] or "") or UNCLASSIFIED_KIND,
            label=_display_name(payload, entity_fallback_name(*identity)),
        )
    return pages


def _native_page_node(context: KnowledgeRequestContext, page: VerifiedPage) -> GraphPreviewNode:
    """The root node of a native answer: its addressed key, its kind and its title.

    The key is the address that was verified, so the row a reader opens is the page it
    came from. The kind and the title come from ``root`` -- the reader's own native
    naming authority -- rather than from a second query that could name it differently.
    """

    info = root(context, Selector(page_key=page.page_key))
    return GraphPreviewNode(
        id=page.page_key,
        kind=str(info.kind or "") or UNCLASSIFIED_KIND,
        label=info.title,
        group=page_group(info.kind),
    )


def _native_fields(
    context: KnowledgeRequestContext, page: VerifiedPage
) -> list[SourceSlice]:
    """The page's own text as the reader's link walker sees it: body, then claims.

    These are the same two field kinds ``fields_for`` builds for a native page read
    (``native`` over the body, ``claim`` over each accepted claim), so the walk below
    reads exactly what the reader's own link list reads.

    The material is measured, never materialized, before it is walked. Sizes come from the
    database (``octet_length`` for the byte caps, ``length`` for the codepoint offsets the
    scanner indexes with), and the claim rows are read only after an aggregate proves the
    page fits, then sliced at the cap. Nothing here loads a body or a claim set and checks
    afterwards: a page that states a million claims must cost one aggregate, not a read of
    a million rows. A page over any cap is refused and says so -- never answered with a
    partial list, which would read as its whole neighborhood.
    """

    row = (
        native_library(context)
        .filter(id=page.root_id)
        .annotate(
            chars=Length("body"),
            octets=Func("body", function="octet_length", output_field=IntegerField()),
        )
        .values("chars", "octets")
        .first()
    )
    if row is None:
        raise KnowledgeNotFound("Page unavailable")
    chars, octets = int(row["chars"] or 0), int(row["octets"] or 0)
    if chars > NATIVE_BODY_CHARS or octets > NATIVE_BODY_BYTES:
        raise KnowledgeServiceError(
            "This page states more text than one neighborhood read enumerates"
        )
    fields = [SourceSlice(kind="native", identity=page.selected_id, start=0, end=chars)]
    claims = scoped(BrainClaim, context).filter(
        page_id=page.root_id, status=BrainClaim.Status.ACCEPTED
    )
    totals = claims.aggregate(
        count=RowCount("id"),
        chars=Sum(Length("text")),
        octets=Sum(Func("text", function="octet_length", output_field=IntegerField())),
    )
    if (
        int(totals["count"] or 0) > NATIVE_CLAIM_CAP
        or int(totals["chars"] or 0) > NATIVE_CLAIM_CHARS
        or int(totals["octets"] or 0) > NATIVE_CLAIM_BYTES
    ):
        raise KnowledgeServiceError(
            "This page states more claims than one neighborhood read enumerates"
        )
    for ordinal, (claim_id, claim_chars) in enumerate(
        claims.order_by("id").annotate(chars=Length("text")).values_list("id", "chars")[
            :NATIVE_CLAIM_CAP
        ]
    ):
        fields.append(
            SourceSlice(
                kind="claim",
                identity=claim_id,
                ordinal=ordinal,
                start=0,
                end=int(claim_chars or 0),
            )
        )
    return fields


def _native_page_target(
    context: KnowledgeRequestContext, key: str, budget: Budget
) -> tuple[GraphPreviewNode, VerifiedPage] | None:
    """The drawn page behind one resolved address, or None when the reader cannot open it.

    ``target_key`` resolves an address; it does not authorize reading what it names. This
    runs the same verifier a page read runs, and a target that verifier refuses is not a
    connection this answer can show -- exactly as the reader records such a mention as
    ``unresolved_or_unavailable`` and draws no link for it.
    """

    progress = VerificationProgress(selector=Selector(page_key=key))
    try:
        verified = verify_page(context, progress, budget)
    except KnowledgeNotFound:
        return None
    if verified is None:
        # The verifier stopped because the shared budget ran out, not because the page
        # was unreadable: that is the catalog's own "library changed, refresh the read"
        # transient (409), never an empty or short answer.
        raise CatalogChanged("Library changed; refresh the read")
    node = _native_target_node(context, verified)
    return None if node is None else (node, verified)


def _native_target_node(
    context: KnowledgeRequestContext, verified: VerifiedPage
) -> GraphPreviewNode | None:
    """The label and kind of one verified page, from the authority that owns it.

    A native or document page is named by ``root``; an accepted page is named by this
    module's own graph rule (its projection identity and display name). A page that
    authority cannot name is not drawn -- the same treatment this module already gives an
    edge whose far endpoint it cannot render.
    """

    key = verified.page_key
    if key.startswith("entity:"):
        using = current_tenant_db_alias()
        rows = list(
            _page_projections(context, using=using, key=key).values_list(
                "id", "object_type", "subject_ref", "current_revision_id"
            )[:1]
        )
        if not rows:
            return None
        revision_id = rows[0][3]
        payloads = (
            {
                revision_id: payload
                for revision_id, payload in AcceptedKnowledgeRevision.objects.using(
                    using
                )
                .filter(organization_id=context.organization_id, id=revision_id)
                .values_list("id", "payload")
            }
            if revision_id is not None
            else {}
        )
        nodes, _ = _node_rows([rows[0]], payloads)
        return next(iter(nodes.values()), None)
    info = root(context, Selector(page_key=key))
    return GraphPreviewNode(
        id=key,
        kind=str(info.kind or "") or UNCLASSIFIED_KIND,
        label=info.title,
        group=page_group(info.kind),
    )


def _native_hop(
    context: KnowledgeRequestContext,
    page: VerifiedPage,
    fields: list[SourceSlice],
    budget: Budget,
    verified_cache: dict[str, tuple[GraphPreviewNode, VerifiedPage] | None] | None = None,
) -> list[tuple[GraphPreviewNode, VerifiedPage]]:
    """Every page this page's own text states, in the reader's order, verified.

    The addresses are the reader's: ``next_mention`` walks the same fields the page read
    walks, ``target_key`` applies the catalog's resolution rule -- typed addresses, entity
    references, and untyped titles matched against accepted native pages only, compared by
    the database -- and ``verify_page`` decides whether the named page may be read.
    An address that resolves to nothing, to several pages, to the page itself or to an
    unreadable page is not a connection, so no row is invented for it and none is counted.

    A walk that stops short -- the budget ran out, or the page states more links than a
    neighborhood read enumerates -- raises instead of returning a short list, because a
    short list here would read as the page's whole neighborhood.
    """

    state = LinkState(
        operation="links",
        query_hash=digest(["graph-neighbors", page.page_key]),
        grants_hash=digest(sorted(context.access_grants)),
        fingerprint=digest([page.page_key]),
        page=page,
        fields=fields,
    )
    rows: list[tuple[GraphPreviewNode, VerifiedPage]] = []
    # The page is seeded as already seen: a page that names itself is not a connection to
    # itself, and the reader's own walk records no self-edge either.
    seen: set[str] = {page.page_key}
    examined = 0
    while True:
        address = next_mention(context, state, budget)
        if address is None:
            break
        examined += 1
        # The cursor is the caller's to advance: ``next_mention`` reports the address it
        # found and leaves the delimiters in place, exactly as the reader's own link walk
        # clears them before asking again.
        state.mention.opening = state.mention.closing = state.mention.pipe = None
        state.mention.target = None
        state.mention.prefix_offset = 0
        state.mention.prefix_open = state.mention.prefix_close = None
        if examined > NATIVE_MENTION_CAP:
            raise KnowledgeServiceError(
                "This page states more links than one neighborhood read enumerates"
            )
        target, _anchor = address
        try:
            key = target_key(context, target, True)
        except (KnowledgeNotFound, KnowledgeServiceError):
            # The reader treats an address it cannot resolve as a mention without a link.
            continue
        if key is None or key in seen:
            continue
        seen.add(key)
        if verified_cache is not None and key in verified_cache:
            opened = verified_cache[key]
        else:
            opened = _native_page_target(context, key, budget)
            if verified_cache is not None:
                verified_cache[key] = opened
        if opened is not None:
            rows.append(opened)
    if state.mention.field != len(state.fields):
        raise CatalogChanged("Library changed; refresh the read")
    return rows


def _native_page_neighbors(
    context: KnowledgeRequestContext,
    page: VerifiedPage,
    *,
    budget: Budget,
    limit: int,
    depth: Literal[1, 2],
) -> PageNeighbors:
    """Which pages one native page connects to, bounded and page-scoped.

    A native page is knowledge in its own right -- the reader serves its body and
    metadata from the Brain tables, not from an accepted projection -- so it has no
    projection root for the accepted path to start from, and its neighborhood is read
    from the same place its content comes from: its own text.

    Every page in the answer, the root included, is opened by the reader's verifier, so a
    page that is proposed, navigational, foreign, source-backed-without-its-lineage or
    otherwise unreadable is never drawn and never counted. ``depth=2`` follows the same
    intent as the projection read -- the pages these neighbors state, one hop further --
    and each second-hop row names the page it was reached through (``via``/``via_label``)
    so a reader never shows a page as if the root had recorded it directly. A second hop
    is taken only through a native page: a native page's links are its own text, which is
    what this read knows how to walk.

    ``coverage.directions`` says ``outgoing`` and nothing else is claimed. A native
    mention lives in the text of the page that states it, and there is no reverse index
    over body text: enumerating the pages that mention this one would mean reading every
    body in the library, the graph-wide traversal D26 forbids on a request path. A page
    whose text names nothing answers an empty neighborhood, which is the truth about it.
    """

    node = _native_page_node(context, page)
    # Within one read_leg snapshot each distinct target page is verified at most once
    # across hops 1 and 2, preventing cyclic cross-links from burning budget repeatedly.
    verified_cache: dict[str, tuple[GraphPreviewNode, VerifiedPage] | None] = {
        page.page_key: (node, page),
    }
    first = _native_hop(context, page, _native_fields(context, page), budget, verified_cache)
    second: list[tuple[GraphPreviewNode, GraphPreviewNode]] = []
    if depth == 2:
        for _neighbor, verified in first:
            if verified.authority != "native_brain":
                continue
            via = _native_page_node(context, verified)
            for deeper, _deeper_page in _native_hop(
                context, verified, _native_fields(context, verified), budget, verified_cache
            ):
                second.append((deeper, via))

    neighbors: list[PageNeighbor] = []
    drawn: set[str] = set()
    population: set[str] = set()
    relationships = 0

    def emit(row: GraphPreviewNode, via: GraphPreviewNode | None) -> None:
        nonlocal relationships
        # The root is excluded before anything is counted: a neighbor that links back to
        # this page is not a connection of it, so it belongs in neither the rows nor the
        # population a cap discloses. Counting it first would report "1 of 2" for a page
        # with one connection.
        if row.id == node.id:
            return
        relationships += 1
        population.add(row.id)
        if row.id in drawn or len(neighbors) >= limit:
            return
        drawn.add(row.id)
        neighbors.append(
            PageNeighbor(
                id=row.id,
                kind=row.kind,
                label=row.label,
                relationship=NATIVE_MENTION_KIND,
                direction="outgoing",
                via=via.id if via is not None else None,
                via_label=via.label if via is not None else None,
            )
        )

    # Nearer hops win: a page this one names directly is not re-labelled as a second-hop
    # result.
    for row, _verified in first:
        emit(row, None)
    for row, via in second:
        emit(row, via)

    truncated = len(population) > len(neighbors)
    return PageNeighbors(
        depth=depth,
        page=node,
        neighbors=neighbors,
        coverage=PageNeighborCoverage(
            rows=len(neighbors),
            relationships=relationships,
            relationship_total=len(population) if truncated else None,
            truncated=truncated,
            directions="outgoing",
        ),
        caps=PageNeighborCaps(neighbors=limit),
    )


def page_neighbors(
    context: KnowledgeRequestContext,
    page_key: str,
    *,
    limit: int = DEFAULT_PAGE_NEIGHBOR_LIMIT,
    depth: Literal[1, 2] = 1,
) -> PageNeighbors:
    """Which pages one page connects to, bounded and page-scoped.

    The page's counted groups ("Tracked companies: 66") have to render their members as
    links. The library-wide preview answers nodes newest-first, so on a large library a
    page's own edges can sit entirely outside its window, and the page's embedded link
    window verifies each edge, which is a statement per member. This read answers from
    the page's own edges instead:

    1. the page's member projections, by stored identity key (one indexed lookup),
    2. one bounded incident-edge page (``LIMIT cap + 1``) per hop,
    3. at most one count per hop, and only when that hop's cap actually bit,
    4. one bulk fetch of the endpoints' projection rows,
    5. one bulk fetch of those projections' current-revision payloads.

    A constant number of statements whatever the library holds, and every row carries
    the endpoint's identity, label and relationship kind, so nothing here needs a fetch
    per member.

    ``depth=2`` exists because a page can name a population its own edges do not touch.
    North Dakota's corpus states "Tracked companies: 66" while the only edges the library
    records into the state are its four metros (``located_in_state``); the companies hang
    off those metros one hop further. Rendering four metros under a company count would
    repeat the defect in a smaller font, so a depth-2 row names the page it was reached
    through (``via``/``via_label``) and never passes a second-hop page off as a direct
    connection.

    A native ``brain:<page id>`` address is a supported page identity of its own, so it is
    answered by :func:`_native_page_neighbors` from that page's own text rather than being
    refused by the projection lookup below.
    """

    _validate_context(context, write=False)
    if not isinstance(limit, int) or limit < 1:
        raise KnowledgeServiceError("Invalid neighbor limit")
    if depth not in (1, 2):
        raise KnowledgeServiceError("Invalid neighbor depth")
    limit = min(limit, GRAPH_PAGE_NEIGHBOR_CAP)
    # One budget for the whole answer, never replenished: a read that spends it refuses
    # instead of looping for a fresh allowance.
    budget = Budget()
    # The platform's read leg: bound organization, JIT off for the identity expression,
    # and a no-op self-heal of any identity key a read would otherwise silently omit.
    with read_leg(context):
        using = current_tenant_db_alias()
        # A reference address costs one indexed lookup here; a semantic key is already
        # the key this read filters on.
        key = semantic_key(context, page_key)
        if key.startswith("brain:"):
            # Upgrade an unconstrained default Budget once for a bounded 2-hop native
            # neighborhood read, while leaving any caller/test-constrained budget intact.
            if budget.rows == SCAN_BUDGET and budget.text_bytes == TEXT_BYTES:
                budget.text_bytes = NATIVE_NEIGHBOR_TEXT_BYTES
                budget.rows = NATIVE_NEIGHBOR_ROW_BUDGET
            # A native page answers this question from its own authority, and the reader's
            # verifier is that authority: it runs native lineage, the current/frozen
            # composition check and canonical verification, which no status-and-type
            # filter performs. It refuses exactly what the page read refuses.
            verified = verify_page(
                context,
                VerificationProgress(selector=Selector(page_key=key)),
                budget,
            )
            if verified is None:
                raise CatalogChanged("Library changed; refresh the read")
            if verified.authority == "native_brain":
                return _native_page_neighbors(
                    context, verified, budget=budget, limit=limit, depth=depth
                )
            # The verifier switched this address to a canonical accepted page: a page
            # backfilled from a projection is a *view of* that page, and only the
            # verifier's own alias may say so -- exactly one accepted source claim whose
            # revision belongs to that projection, valid native histories, a current
            # identity row and a successful canonical verification. A page that merely
            # carries the pointer keeps refusing, as the reader refuses it. From here the
            # accepted-projection route below answers unchanged.
            key = verified.selector.page_key
        roots = _page_projections(context, using=using, key=key)
        # One member names the page and proves it exists. The edges are matched against
        # the member *queryset*, not a fetched id list, so a page made of hundreds of
        # field records never inflates a fetch: every row below is bounded by the cap.
        root_row = next(
            iter(
                roots.values_list(
                    "id", "object_type", "subject_ref", "current_revision_id"
                )[:1]
            ),
            None,
        )
        if root_row is None:
            raise KnowledgeNotFound("Page unavailable")
        members = roots.values("id")
        visible = _visible_projections(
            context, _eligible_projections(context, using=using)
        )
        visible_ids = visible.values("id")

        def incident_to(endpoint_ids) -> QuerySet:
            """One hop out of a bounded set of projections."""

            return (
                AcceptedKnowledgeRelationship.objects.using(using)
                .filter(organization_id=context.organization_id)
                .filter(
                    Q(source_projection_id__in=endpoint_ids)
                    | Q(target_projection_id__in=endpoint_ids)
                )
                .order_by("-created_at", "-id")
            )

        def visible_population(hop: QuerySet, endpoint_ids) -> QuerySet:
            """The edges of one hop this caller could actually have been shown.

            An edge whose far endpoint the caller may not read is not a connection it can
            see, and neither is an edge between two member projections of the same page:
            the row loop drops both, so the disclosed population excludes both.
            """

            return hop.filter(
                Q(
                    source_projection_id__in=endpoint_ids,
                    target_projection_id__in=visible_ids,
                )
                | Q(
                    target_projection_id__in=endpoint_ids,
                    source_projection_id__in=visible_ids,
                )
            ).exclude(
                source_projection_id__in=endpoint_ids,
                target_projection_id__in=endpoint_ids,
            )

        first_hop = incident_to(members)
        first_rows = list(
            first_hop.values_list(
                "id",
                "source_projection_id",
                "target_projection_id",
                "relationship_type",
            )[: limit + 1]
        )
        first_truncated = len(first_rows) > limit
        first_rows = first_rows[:limit]

        # Which end of each selected edge is this page: one equality read over at most
        # two ids per selected row, so direction never needs a fetch per member.
        candidate_ids = {row[1] for row in first_rows} | {row[2] for row in first_rows}
        root_ids = (
            set(roots.filter(id__in=candidate_ids).values_list("id", flat=True))
            if candidate_ids
            else set()
        )

        second_rows: list[tuple[uuid.UUID, uuid.UUID, uuid.UUID, str]] = []
        second_truncated = False
        second_hop = AcceptedKnowledgeRelationship.objects.using(using).none()
        via_ids: set[uuid.UUID] = set()
        # A path through a neighbor keeps its bearing: a second hop that turns back
        # towards the page is a row under this page, and one that wanders sideways is not.
        via_direction: dict[uuid.UUID, Literal["outgoing", "incoming"]] = {}
        if depth == 2 and first_rows:
            for _edge_id, source_id, target_id, _relationship in first_rows:
                outgoing = source_id in root_ids
                via = target_id if outgoing else source_id
                if via in root_ids:
                    continue
                via_ids.add(via)
                via_direction.setdefault(via, "outgoing" if outgoing else "incoming")
            if via_ids:
                second_hop = incident_to(via_ids).exclude(
                    id__in=[row[0] for row in first_rows]
                )
                second_rows = list(
                    second_hop.values_list(
                        "id",
                        "source_projection_id",
                        "target_projection_id",
                        "relationship_type",
                    )[: limit + 1]
                )
                second_truncated = len(second_rows) > limit
                second_rows = second_rows[:limit]

        def continues(row, via: uuid.UUID) -> bool:
            """Whether this second-hop edge carries on the way the first one came."""

            _edge_id, _source_id, target_id, _relationship = row
            points_at_via = target_id == via
            return points_at_via == (via_direction[via] == "incoming")

        endpoint_ids = {
            row[1] if row[2] in root_ids else row[2] for row in first_rows
        } - root_ids
        for row in second_rows:
            via = row[1] if row[1] in via_ids else row[2]
            if not continues(row, via):
                continue
            endpoint_ids.add(row[2] if row[1] in via_ids else row[1])
        endpoint_ids -= root_ids
        endpoint_rows = (
            list(
                visible.filter(id__in=endpoint_ids).values_list(
                    "id", "object_type", "subject_ref", "current_revision_id"
                )
            )
            if endpoint_ids
            else []
        )
        revision_ids = {row[3] for row in endpoint_rows if row[3] is not None}
        if root_row[3] is not None:
            revision_ids.add(root_row[3])
        payloads = (
            {
                revision_id: payload
                for revision_id, payload in AcceptedKnowledgeRevision.objects.using(
                    using
                )
                .filter(organization_id=context.organization_id, id__in=revision_ids)
                .values_list("id", "payload")
            }
            if revision_ids
            else {}
        )
        pages = _neighbor_pages(endpoint_rows, payloads)
        root_page = _neighbor_pages([root_row], payloads)[root_row[0]]
        # A via the caller may not read is not a path: its hop-2 edges must not surface as
        # direct connections, and its population is not one this answer could have shown.
        readable_vias = {via_id for via_id in via_ids if via_id in pages}

        neighbors: list[PageNeighbor] = []
        seen: set[tuple[str, str, str]] = set()
        drawn_from = 0
        truncated = first_truncated or second_truncated
        if truncated:
            # Both hops' populations, not only the hops whose cap bit: the disclosed total
            # is the whole set this answer could have shown, so it never sits below the
            # rows it already holds.
            relationship_total = visible_population(first_hop, members).count() + (
                visible_population(second_hop, readable_vias).count()
                if second_rows and readable_vias
                else 0
            )
        else:
            relationship_total = None

        def emit(
            rows: list[tuple[uuid.UUID, uuid.UUID, uuid.UUID, str]],
            far_end,
            direction_of,
            via: GraphPreviewNode | None,
        ) -> None:
            nonlocal drawn_from
            for _edge_id, source_id, target_id, relationship_type in rows:
                direction = direction_of(source_id)
                other = pages.get(far_end(source_id, target_id))
                if other is None or other.id == root_page.id:
                    continue
                # An edge whose far endpoint this caller may not read is not a connection
                # it can see, so it counts in neither the rows nor the edges behind them.
                drawn_from += 1
                identity = (other.id, relationship_type, direction)
                if identity in seen:
                    continue
                seen.add(identity)
                neighbors.append(
                    PageNeighbor(
                        id=other.id,
                        kind=other.kind,
                        label=other.label,
                        relationship=relationship_type,
                        direction=direction,
                        via=via.id if via is not None else None,
                        via_label=via.label if via is not None else None,
                    )
                )

        # Nearer hops win: a page the state records directly is never re-labelled as a
        # second-hop result.
        emit(
            first_rows,
            lambda source_id, target_id: (
                target_id if source_id in root_ids else source_id
            ),
            lambda source_id: "outgoing" if source_id in root_ids else "incoming",
            None,
        )
        if second_rows:
            for via_id in readable_vias:
                hop_rows = [row for row in second_rows if continues(row, via_id)]
                if not hop_rows:
                    continue
                emit(
                    hop_rows,
                    lambda source_id, target_id, via_id=via_id: (
                        source_id if target_id == via_id else target_id
                    ),
                    lambda _source_id, via_id=via_id: via_direction[via_id],
                    pages.get(via_id),
                )

        return PageNeighbors(
            depth=depth,
            page=root_page,
            neighbors=neighbors,
            coverage=PageNeighborCoverage(
                rows=len(neighbors),
                relationships=drawn_from,
                relationship_total=relationship_total,
                truncated=truncated,
            ),
            caps=PageNeighborCaps(neighbors=limit),
        )


__all__ = [
    "DEFAULT_PAGE_NEIGHBOR_LIMIT",
    "GRAPH_PAGE_NEIGHBOR_CAP",
    "GRAPH_PREVIEW_EDGE_CAP",
    "GRAPH_PREVIEW_NODE_CAP",
    "GraphPreview",
    "GraphPreviewCaps",
    "GraphPreviewCoverage",
    "GraphPreviewEdge",
    "GraphPreviewNode",
    "PageNeighbor",
    "PageNeighborCaps",
    "PageNeighborCoverage",
    "PageNeighbors",
    "graph_preview",
    "page_neighbors",
]
