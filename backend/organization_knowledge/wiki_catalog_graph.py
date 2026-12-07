"""Cursor-paged library graph: every catalog identity is a node with only its own edges.

This complies with D26's "no graph-wide traversal on the request path" only while it
stays catalog enumeration: nodes come from the existing identity population, never
from an edge; each page reports its own one-hop edges; there is no frontier,
recursion or server-side continuation chaining; and each request is bounded and
receipted. Edge-driven expansion would be graph-wide traversal.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import islice
from typing import Annotated, Literal, Self, TypedDict, cast
from uuid import UUID

from pydantic import Field, model_validator
from rest_framework.renderers import JSONRenderer

from . import wiki_catalog_contracts as wire
from ._wiki_catalog_identity_refs import IdentityFormat, catalog_version, identity_scope
from ._wiki_catalog_sources import (
    CATALOG_REQUEST_SECONDS,
    Budget,
    CatalogChanged,
    SourceSlice,
    VerifiedPage,
    begin_operation_proofs,
    collection_state,
    digest,
    earlier,
    enable_request_memo,
    fingerprint,
    load_state,
    operation_proofs,
    predicate_material,
    read_leg,
    request_memo,
    require_fresh,
    save_state,
    verify_claim,
)
from .object_types import load_organization_labels
from .services import KnowledgeNotFound, KnowledgeRequestContext, KnowledgeServiceError
from .wiki_catalog import (
    begin_population,
    library_physical_guard,
    population_remaining,
    verified_entry,
)
from .wiki_catalog_links import LinkState, reverse_links

LIBRARY_GRAPH_LIMIT = 100
Count = Annotated[int, Field(ge=0, strict=True)]
MENTION_FIELDS: dict[str, Literal["article_body", "native_body", "native_claim"]] = {
    "article": "article_body",
    "native": "native_body",
    "claim": "native_claim",
}


class MentionSpan(wire.Closed):
    """Exact code-point location of ``[[...]]`` in its source field; window-independent."""

    kind: Literal["mention_span"] = "mention_span"
    field: Literal["article_body", "native_body", "native_claim"]
    claim_id: UUID | None
    start: Count
    end: Annotated[int, Field(strict=True)]

    @model_validator(mode="after")
    def exact(self) -> Self:
        if (self.claim_id is not None) != (self.field == "native_claim"):
            raise ValueError("mention claim identity mismatch")
        if self.end <= self.start + 3:
            raise ValueError("mention span cannot hold a wikilink")
        return self


class NativeLinkBasis(wire.Closed):
    kind: Literal["native_link"] = "native_link"
    link_id: UUID
    status: str | None
    as_of: datetime | None
    valid_to: datetime | None
    predicate_label: str | None


SourceBasis = Annotated[
    wire.AcceptedClaim | MentionSpan | NativeLinkBasis, Field(discriminator="kind")
]
# Walker-side basis: the source claim, or the mention's span within its source field.
Basis = wire.AcceptedClaim | SourceSlice


class LibraryEdge(wire.Closed):
    origin: Literal[
        "accepted_relationship",
        "article_mention",
        "native_mention",
        "native_relationship",
    ]
    source_page_key: wire.PageKey
    source_revision: wire.RevisionRef
    source_basis: SourceBasis
    target_page_key: wire.PageKey | None
    target_revision: wire.RevisionRef | None
    relationship_type: wire.Text | None
    resolution: Literal["resolved", "unresolved_or_unavailable", "ambiguous"]
    anchor_text: str
    evidence_revision_id: UUID | None

    @model_validator(mode="after")
    def provenance(self) -> Self:
        wire.link_endpoints(self)
        basis, source = self.source_basis, self.source_revision
        if self.origin == "accepted_relationship":
            exact = (
                isinstance(basis, wire.AcceptedClaim)
                and isinstance(source, wire.AcceptedSet)
                and not source.current_revision_ids
            )
        elif self.origin == "native_relationship":
            exact = isinstance(basis, NativeLinkBasis) and source.kind in (
                "native",
                "native_unversioned",
            )
        elif self.origin == "article_mention":
            exact = (
                isinstance(basis, MentionSpan)
                and basis.field == "article_body"
                and source.kind == "article"
            )
        else:
            exact = (
                isinstance(basis, MentionSpan)
                and basis.field in ("native_body", "native_claim")
                and source.kind in ("native", "native_unversioned")
            )
        if not exact:
            raise ValueError("edge source basis mismatch")
        return self


class LibraryCoverage(wire.Closed):
    nodes_loaded: Count
    edges_loaded: Count
    complete: wire.Flag


class LibraryGraphPage(wire.Closed):
    schema_version: Literal["company_brain_catalog.v1", "company_brain_catalog.v2"] = (
        Field(default_factory=catalog_version)
    )
    scope: Literal["library"] = "library"
    nodes: list[wire.CatalogEntry]
    edges: list[LibraryEdge]
    coverage: LibraryCoverage
    pagination: wire.CatalogPagination
    read_state: wire.CollectionReadState
    receipt: wire.CatalogReceipt

    @model_validator(mode="after")
    def bounded_walk(self) -> Self:
        if self.read_state.purpose != "library_graph":
            raise ValueError("library graph binding required")
        if max(len(self.nodes), len(self.edges)) > self.pagination.limit:
            raise ValueError("library graph window exceeds its limit")
        revisions = {node.page_key: node.revision for node in self.nodes}
        if len(revisions) != len(self.nodes):
            raise ValueError("duplicate library node")
        for node in self.nodes:
            if (
                node.authority_kind == "derived_view"
                or node.matched_fields
                or node.excerpt is not None
            ):
                raise ValueError("library nodes are metadata-only catalog pages")
        if self.coverage.complete != self.pagination.complete:
            raise ValueError("coverage completeness mismatch")
        if self.coverage.nodes_loaded < len(
            self.nodes
        ) or self.coverage.edges_loaded < len(self.edges):
            raise ValueError("coverage below the returned window")
        for edge in self.edges:
            if (
                revisions.get(edge.source_page_key, edge.source_revision)
                != edge.source_revision
            ):
                raise ValueError("edge source revision differs from its node")
            target = edge.target_page_key
            if target is not None and revisions.get(target, edge.target_revision) != (
                edge.target_revision
            ):
                raise ValueError("edge target revision differs from its node")
        return self


def mention_span(location: SourceSlice) -> MentionSpan:
    if location.kind not in MENTION_FIELDS:
        raise ValueError(
            "Library sources are current; frozen fields are not library sources"
        )
    return MentionSpan(
        field=MENTION_FIELDS[location.kind],
        claim_id=location.identity if location.kind == "claim" else None,
        start=location.start,
        end=location.end,
    )


@dataclass
class LibraryCollector:
    """The walker's library sink: per-request envelopes, bounds and visible digest."""

    context: KnowledgeRequestContext
    state: LinkState
    budget: Budget
    limit: int
    nodes: list[wire.CatalogEntry] = field(default_factory=list)
    edges: list[LibraryEdge] = field(default_factory=list)
    #: The tenant's Level 2 labels, read once for the whole walk.
    vocabulary: dict[str, str] = field(default_factory=dict)

    def room(self) -> bool:
        budget = self.budget
        return (
            budget.pages > 0
            and budget.units > 0
            and not budget.expired()
            and len(self.nodes) < self.limit
            and len(self.edges) < self.limit
        )

    def edge_room(self) -> int:
        return self.limit - len(self.edges)

    def admit(self, item: wire.CatalogEntry | LibraryEdge) -> bool:
        rendered = item.model_dump(mode="json")
        size = len(JSONRenderer().render(rendered)) + 1
        if size > self.budget.response_bytes:
            return False
        self.budget.response_bytes -= size
        self.state.visible_hash = digest([self.state.visible_hash, rendered])
        return True

    def node(self, page: VerifiedPage) -> bool:
        if len(self.nodes) >= self.limit or not self.budget.take(3):
            return False
        if not self.vocabulary:
            self.vocabulary = load_organization_labels(self.context.organization_id)
        entry = verified_entry(self.context, page, vocabulary=self.vocabulary)
        if not self.admit(entry):
            return False
        self.nodes.append(entry)
        self.state.nodes_loaded += 1
        return True

    def edge(self, link: wire.Link, basis: Basis) -> bool:
        source = self.state.page
        if source is None or len(self.edges) >= self.limit:
            return False
        edge = LibraryEdge(
            origin=link.origin,
            source_page_key=link.source_page_key,
            source_revision=source.displayed_revision,
            source_basis=basis
            if isinstance(basis, wire.AcceptedClaim)
            else mention_span(basis),
            target_page_key=link.target_page_key,
            target_revision=link.target_revision,
            relationship_type=link.relationship_type,
            resolution=link.resolution,
            anchor_text=link.anchor_text,
            evidence_revision_id=link.evidence_revision_id,
        )
        if not self.admit(edge):
            return False
        self.edges.append(edge)
        self.state.edges_loaded += 1
        return True


def library_graph(
    context: KnowledgeRequestContext,
    *,
    cursor: str | None = None,
    limit: int = LIBRARY_GRAPH_LIMIT,
    expected_token: str | None = None,
    identity_format: IdentityFormat | None = None,
) -> LibraryGraphPage:
    if type(limit) is not int or not 1 <= limit <= LIBRARY_GRAPH_LIMIT:
        raise KnowledgeServiceError("Invalid catalog bound")
    if cursor is None and expected_token is not None:
        raise KnowledgeServiceError("A read state belongs to a continuation")
    with read_leg(context), identity_scope(context, identity_format, token=cursor):
        fp, guard = fingerprint(context), library_physical_guard(context)
        if operation_proofs(context) is None and request_memo(context, "operation_proofs") is not None:
            begin_operation_proofs(context, fp)
        qh = digest(["library_graph", limit])
        if cursor is not None:
            state = load_state(
                context,
                cursor,
                operation="library_graph",
                query_hash=qh,
                current_fingerprint=fp,
                state_model=LinkState,
            )
            if not isinstance(state, LinkState) or state.direction != "library":
                raise KnowledgeNotFound("Page unavailable")
            if expected_token != cursor:
                raise CatalogChanged("Read state does not match continuation")
            if state.physical_guard != guard:
                raise CatalogChanged("Library changed; refresh the read")
        else:
            state = LinkState(
                operation="library_graph",
                direction="library",
                query_hash=qh,
                grants_hash=digest(sorted(context.access_grants)),
                fingerprint=fp,
                physical_guard=guard,
            )
        budget = Budget()
        budget.deadline = time.monotonic() + CATALOG_REQUEST_SECONDS
        collector = LibraryCollector(context, state, budget, limit)
        _, complete = reverse_links(context, state, budget, limit, collector)
        if fingerprint(context) != fp or library_physical_guard(context) != guard:
            raise CatalogChanged("Library changed; refresh the read")
        token, receipt = save_state(
            context, state, count=len(collector.nodes) + len(collector.edges)
        )
        return LibraryGraphPage(
            nodes=collector.nodes,
            edges=collector.edges,
            coverage=LibraryCoverage(
                nodes_loaded=state.nodes_loaded,
                edges_loaded=state.edges_loaded,
                complete=complete,
            ),
            pagination=wire.CatalogPagination(
                limit=limit, next_cursor=None if complete else token, complete=complete
            ),
            # Public digest of emitted nodes and edges only; the private fingerprint
            # aggregates rows this caller cannot see.
            read_state=collection_state(
                token, state.visible_hash or digest([]), "library_graph", qh
            ),
            receipt=receipt,
        )


class MetadataReadExceeded(KnowledgeServiceError):
    """A whole population cannot be represented within this read's existing bounds."""


@dataclass(frozen=True)
class MetadataContinuation:
    """Renew work only after a retained checkpoint advances, under one deadline.

    A consumer handed an already-spent allowance gets one fresh attempt. An
    unchanged checkpoint on that fresh attempt is a refusal, never EOF or denial.
    """

    deadline: float

    def budget(self) -> Budget:
        if time.monotonic() >= self.deadline:
            raise MetadataReadExceeded("Whole Brain metadata exceeded its time budget")
        return Budget(deadline=self.deadline)

    def resume(self, before: str, after: str, *, inherited: bool = False) -> Budget:
        budget = self.budget()
        if before == after and not inherited:
            raise MetadataReadExceeded(
                "Whole Brain metadata made no verification progress within its work budget"
            )
        return budget


class RelationshipRow(TypedDict):
    source_projection_id: UUID
    target_projection_id: UUID
    source_projection__current_revision_id: UUID
    evidence_revision_id: UUID
    relationship_type: str


@dataclass
class RelationshipReservation:
    budget: Budget

    def redeem(self) -> Budget:
        # The original verifier takes this reserved initial metadata row itself.
        self.budget.rows += 1
        return self.budget


@dataclass
class RelationshipRows(Iterator[RelationshipRow]):
    context: KnowledgeRequestContext
    rows: Iterator[RelationshipRow]
    visible_ids: set[UUID]
    continuation: MetadataContinuation
    completed: dict[tuple[UUID, bool], bool]
    batch: tuple[RelationshipRow, ...] = ()
    index: int = 0
    ready: bool = False
    reservations: dict[UUID, RelationshipReservation] = field(default_factory=dict)

    def __iter__(self) -> Self:
        return self

    def __next__(self) -> RelationshipRow:
        if self.ready and self.index == len(self.batch):
            for reservation in self.reservations.values():
                reservation.redeem()
            self.reservations.clear()
            self.batch, self.index, self.ready = (), 0, False
        if not self.batch:
            allowance = self.continuation.budget()
            if allowance.rows < 1:
                raise MetadataReadExceeded("Relationship metadata acquisition has no funded allowance")
            self.batch = tuple(islice(self.rows, 48))
            if not self.batch:
                raise StopIteration
        if not self.ready:
            identities = sorted({
                row["evidence_revision_id"] for row in self.batch
                if row["source_projection__current_revision_id"] in self.visible_ids
                and (row["evidence_revision_id"], True) not in self.completed
            })
            staged: dict[UUID, RelationshipReservation] = {}
            try:
                for identity in identities:
                    budget = self.continuation.budget()
                    if not budget.take():
                        raise MetadataReadExceeded(
                            "Relationship metadata acquisition has no funded allowance"
                        )
                    staged[identity] = RelationshipReservation(budget)
                if identities:
                    predicate_material(self.context, identities, historical=True)
            except BaseException:
                for reservation in staged.values():
                    reservation.redeem()
                raise
            self.reservations = staged
            self.ready = True
        row = self.batch[self.index]
        self.index += 1
        return row

    def verification_budget(self, identity: UUID, historical: bool) -> Budget:
        allowance = self.continuation.budget()  # Preserve the original per-attempt deadline.
        reservation = self.reservations.pop(identity, None) if historical else None
        return reservation.redeem() if reservation is not None else allowance


def relationship_rows(
    context: KnowledgeRequestContext,
    rows: Iterable[RelationshipRow],
    visible_ids: set[UUID],
    continuation: MetadataContinuation,
    completed: dict[tuple[UUID, bool], bool] | None = None,
) -> RelationshipRows:
    return RelationshipRows(context, iter(rows), visible_ids, continuation,
                            completed if completed is not None else {})


class LibraryMetadata(wire.Closed):
    schema_version: Literal["company_brain_metadata.v1"] = "company_brain_metadata.v1"
    revision: wire.Text
    complete: Literal[True] = True
    nodes: list[wire.CatalogEntry]
    edges: list[LibraryEdge]
    coverage: LibraryCoverage

    @model_validator(mode="after")
    def closure(self) -> Self:
        revisions = {node.page_key: node.revision for node in self.nodes}
        if len(revisions) != len(self.nodes):
            raise ValueError("Duplicate metadata identity")
        if (
            not self.coverage.complete
            or self.coverage.nodes_loaded != len(self.nodes)
            or self.coverage.edges_loaded != len(self.edges)
        ):
            raise ValueError("Metadata counts differ from population")
        for edge in self.edges:
            if revisions.get(edge.source_page_key) != edge.source_revision:
                raise ValueError("Metadata source missing or changed")
            if (
                edge.target_page_key is not None
                and revisions.get(edge.target_page_key) != edge.target_revision
            ):
                raise ValueError("Metadata target missing or changed")
        return self


def library_metadata(
    context: KnowledgeRequestContext,
    *,
    identity_format: IdentityFormat | None = None,
    metadata_only: bool = False,
) -> LibraryMetadata:
    """One bounded catalog enumeration; no edge can add a page to the population.

    Each batch retains the catalog's work limits and verification. The entire read
    retains its four-second deadline and two-MiB transport limit. A spent batch
    cannot be mistaken for EOF, and no incomplete population is returned.
    """
    from django.utils import timezone

    from ._wiki_catalog_sources import ClaimProgress, scoped
    from .models import (
        AcceptedKnowledgeRelationship,
        BrainLink,
    )
    from .wiki_catalog import PopulationMaterial, scan_population

    # Direct callers and transport callers share the same request-local query memo.
    # A new context prevents reads from retaining material after this call returns.
    context = enable_request_memo(replace(context))
    deadline = time.monotonic() + CATALOG_REQUEST_SECONDS
    continuation = MetadataContinuation(deadline)
    with read_leg(context), identity_scope(context, identity_format):
        opening, guard = fingerprint(context), library_physical_guard(context)
        proofs = begin_operation_proofs(context, opening)
        query = wire.CatalogQuery()
        progress = begin_population(query)
        material = PopulationMaterial()
        pages: dict[str, VerifiedPage] = {}
        nodes: list[wire.CatalogEntry] = []
        remaining = 2 * 1024 * 1024 - 8192

        def admit(item: wire.Closed) -> None:
            nonlocal remaining
            remaining -= len(JSONRenderer().render(item.model_dump(mode="json"))) + 1
            if remaining < 0 or time.monotonic() >= deadline:
                raise MetadataReadExceeded(
                    "Whole Brain metadata exceeded its byte or time budget"
                )

        def population_checkpoint() -> str:
            # A fully loaded batch can spend the allowance before its first page.
            # Include it as well as nested claim/hash/document verification state.
            return digest([progress.model_dump(mode="json"), material.cursor, material.index])

        budget = continuation.budget()
        while population_remaining(progress):
            before = population_checkpoint()
            entries, _ = scan_population(
                context,
                query,
                progress,
                budget,
                80,
                verified_pages=pages,
                metadata_only=True,
                material=material,
            )
            for entry in entries:
                node = entry.model_copy(update={"excerpt": None, "matched_fields": []})
                admit(node)
                nodes.append(node)
            if population_remaining(progress):
                budget = continuation.resume(before, population_checkpoint())
            elif time.monotonic() >= deadline:
                raise MetadataReadExceeded(
                    "Whole Brain metadata exceeded its time budget"
                )

        native = {
            page.root_id: key
            for key, page in pages.items()
            if page.authority == "native_brain"
        }

        native_row_bound = remaining // 64

        def native_rows():
            if not native:
                return []
            rows = list(
                scoped(BrainLink, context)
                .filter(source_page_id__in=native, target_page_id__in=native)
                .exclude(status__in=["retracted", "superseded"])
                .order_by("id")
                .values(
                    "id",
                    "source_page_id",
                    "target_page_id",
                    "anchor_text",
                    "predicate",
                    "predicate_label",
                    "status",
                    "as_of",
                    "valid_to",
                )[: native_row_bound + 1]
            )
            if len(rows) > native_row_bound:
                raise MetadataReadExceeded(
                    "Native links exceeded the metadata byte budget"
                )
            return rows

        stored_links = native_rows()
        now = timezone.now()

        def active_native_rows(at: datetime):
            return [
                row
                for row in stored_links
                if (row["valid_to"] is None or row["valid_to"] > at)
                and (row["as_of"] is None or row["as_of"] <= at)
            ]

        active_links = active_native_rows(now)
        recheck_after = progress.recheck_after
        revision = digest(
            [
                opening,
                str(context.organization_id),
                str(context.actor_id),
                sorted(context.access_grants),
                [node.model_dump(mode="json") for node in nodes],
                active_links,
            ]
        )
        if metadata_only:
            if (
                fingerprint(context) != opening
                or library_physical_guard(context) != guard
                or native_rows() != stored_links
                or active_native_rows(timezone.now()) != active_links
            ):
                raise CatalogChanged("Library changed; refresh the read")
            require_fresh(recheck_after)
            if time.monotonic() >= deadline:
                raise MetadataReadExceeded(
                    "Whole Brain metadata exceeded its time budget"
                )
            return LibraryMetadata(
                revision=revision,
                nodes=nodes,
                edges=[],
                coverage=LibraryCoverage(
                    nodes_loaded=len(nodes), edges_loaded=0, complete=True
                ),
            )
        by_key = {node.page_key: node for node in nodes}
        # Membership is published only after the entire canonical verifier (including
        # role dependencies) completes, then consumed only for admitted pages.
        projection_keys: dict[UUID, str] = {}
        visible_ids: set[UUID] = set()
        for key, page in pages.items():
            if page.authority != "accepted_claims":
                continue
            members = proofs.members.get(proofs.page_key(page))
            if members is None or len(members) != page.member_count:
                raise CatalogChanged("Incomplete admitted member proof")
            for member in members:
                if member.key != page.page_key:
                    raise CatalogChanged("Admitted member identity changed")
                projection_keys[member.projection_id] = key
                visible_ids.add(member.id)
        edges: list[LibraryEdge] = []
        verified_evidence: dict[tuple[UUID, bool], bool] = {}
        if projection_keys:
            rows = (
                scoped(AcceptedKnowledgeRelationship, context)
                .filter(
                    source_projection_id__in=projection_keys,
                    target_projection_id__in=projection_keys,
                    source_projection__organization_id=context.organization_id,
                    target_projection__organization_id=context.organization_id,
                    evidence_revision__organization_id=context.organization_id,
                )
                .values(
                    "source_projection_id",
                    "target_projection_id",
                    "source_projection__current_revision_id",
                    "evidence_revision_id",
                    "relationship_type",
                )
                .iterator(chunk_size=200)
            )
            relationship_material = relationship_rows(
                context, cast(Iterator[RelationshipRow], rows), visible_ids,
                continuation, verified_evidence,
            )
            for relationship in relationship_material:
                source_id = relationship["source_projection__current_revision_id"]
                if source_id not in visible_ids:
                    continue
                evidence_id = relationship["evidence_revision_id"]
                allowed_edge = True
                for revision_id, historical in (
                    (source_id, False),
                    (evidence_id, True),
                ):
                    cache_key = (revision_id, historical)
                    if cache_key not in verified_evidence:
                        claim_progress = ClaimProgress(
                            revision_id=revision_id, historical=historical
                        )
                        budget = relationship_material.verification_budget(revision_id, historical)
                        while True:
                            before = claim_progress.model_dump_json()
                            allowed, expiry = verify_claim(context, claim_progress, budget)
                            recheck_after = earlier(recheck_after, expiry)
                            require_fresh(recheck_after)
                            if allowed is not None:
                                break
                            budget = continuation.resume(
                                before, claim_progress.model_dump_json()
                            )
                        verified_evidence[cache_key] = allowed
                    if not verified_evidence[cache_key]:
                        allowed_edge = False
                        break
                if not allowed_edge:
                    continue
                source = by_key[projection_keys[relationship["source_projection_id"]]]
                target = by_key[projection_keys[relationship["target_projection_id"]]]
                edge = LibraryEdge(
                    origin="accepted_relationship",
                    source_page_key=source.page_key,
                    source_revision=source.revision,
                    source_basis=wire.AcceptedClaim(revision_id=source_id),
                    target_page_key=target.page_key,
                    target_revision=target.revision,
                    relationship_type=relationship["relationship_type"],
                    resolution="resolved",
                    anchor_text=relationship["relationship_type"],
                    evidence_revision_id=evidence_id,
                )
                admit(edge)
                edges.append(edge)

        for row in active_links:
            source, target = (
                by_key[native[row["source_page_id"]]],
                by_key[native[row["target_page_id"]]],
            )
            edge = LibraryEdge(
                origin="native_relationship",
                source_page_key=source.page_key,
                source_revision=source.revision,
                source_basis=NativeLinkBasis(
                    link_id=row["id"],
                    status=row["status"],
                    as_of=row["as_of"],
                    valid_to=row["valid_to"],
                    predicate_label=row["predicate_label"],
                ),
                target_page_key=target.page_key,
                target_revision=target.revision,
                relationship_type=row["predicate"]
                if row["status"] == "accepted"
                else None,
                resolution="resolved",
                anchor_text=row["anchor_text"],
                evidence_revision_id=None,
            )
            admit(edge)
            edges.append(edge)
        # Text mentions still use the existing exact-span parser and authority checks.
        from ._wiki_catalog_sources import DeliveryProgress
        from ._wiki_catalog_windows import read_content_window
        from .wiki_catalog_links import BoundWindow, binding_for, fields_for, outgoing

        for key, page in pages.items():
            if page.authority not in ("authored_article", "native_brain"):
                continue
            reader = DeliveryProgress(verified=page)
            while True:
                budget = continuation.budget()
                start = reader.model_copy(deep=True)
                material = read_content_window(context, reader, budget)
                binding = binding_for(
                    material, page, index=start.window_index, fingerprint_value=opening
                )
                state = LinkState(
                    operation="library_graph",
                    query_hash=digest([]),
                    grants_hash=digest(sorted(context.access_grants)),
                    fingerprint=opening,
                    page=page,
                )
                state.fields = fields_for(BoundWindow(page, material, start, binding))

                def emit(
                    link: wire.Link,
                    basis: Basis,
                    *,
                    key: str = key,
                    page: VerifiedPage = page,
                ) -> bool:
                    target = link.target_page_key
                    # A target outside this exact population remains opaque.
                    if target is not None and target not in by_key:
                        link = link.model_copy(
                            update={
                                "target_page_key": None,
                                "target_revision": None,
                                "resolution": "unresolved_or_unavailable",
                            }
                        )
                    edge = LibraryEdge(
                        origin=link.origin,
                        source_page_key=key,
                        source_revision=page.displayed_revision,
                        source_basis=(
                            basis
                            if isinstance(basis, wire.AcceptedClaim)
                            else mention_span(basis)
                        ),
                        target_page_key=link.target_page_key,
                        target_revision=link.target_revision,
                        relationship_type=link.relationship_type,
                        resolution=link.resolution,
                        anchor_text=link.anchor_text,
                        evidence_revision_id=link.evidence_revision_id,
                    )
                    admit(edge)
                    edges.append(edge)
                    return True

                inherited = budget != Budget(deadline=deadline)
                while True:
                    before = state.model_dump_json()
                    _, complete = outgoing(
                        context, state, binding, budget, 100, emit=emit
                    )
                    recheck_after = earlier(recheck_after, state.recheck_after)
                    if complete:
                        break
                    budget = continuation.resume(
                        before, state.model_dump_json(), inherited=inherited
                    )
                    inherited = False
                if material.complete:
                    break
                # Window numbering alone cannot make an empty stalled read progress.
                continuation.resume(start.model_dump_json(), reader.model_dump_json())
                reader.window_index += 1
        if (
            fingerprint(context) != opening
            or library_physical_guard(context) != guard
            or native_rows() != stored_links
        ):
            raise CatalogChanged("Library changed; refresh the read")
        require_fresh(recheck_after)
        if active_native_rows(timezone.now()) != active_links:
            raise CatalogChanged("Library link validity changed; refresh the read")

        if time.monotonic() >= deadline:
            raise MetadataReadExceeded("Whole Brain metadata exceeded its time budget")
        return LibraryMetadata(
            revision=revision,
            nodes=nodes,
            edges=edges,
            coverage=LibraryCoverage(
                nodes_loaded=len(nodes), edges_loaded=len(edges), complete=True
            ),
        )
