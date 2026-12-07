"""One authorized library population, with independent list and facet continuations."""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Mapping

from django.db.models import Case, Exists, F, IntegerField, OuterRef, Q, Value, When
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Greatest, Lower, StrIndex, Substr
from tenancy.connection_manager import current_tenant_db_alias

from . import _wiki_catalog_sources as sources
from . import wiki_catalog_contracts as wire
from .business_pages import PAGE_TYPE_RANK, brain_type_for
from ._wiki_catalog_documents import document_root, document_rows, root
from ._wiki_catalog_identity_refs import IdentityFormat, identity_scope, public_key
from ._wiki_catalog_sources import (
    Budget,
    CandidateScan,
    CandidateSelection,
    CatalogChanged,
    ClaimMeta,
    ClaimProgress,
    DeliveryProgress,
    PrivateState,
    PageMemberRead,
    predicate_material,
    Progress,
    Selector,
    VerificationProgress,
    VerifiedPage,
    article_rows,
    claim_metadata,
    claim_metadata_rows,
    collection_state,
    digest,
    earlier,
    evidence_index,
    fingerprint,
    identity_rows,
    indexed_identity_keys,
    load_state,
    next_indexed_identity,
    operation_proofs,
    physical_guard,
    read_leg,
    recent_window_truncated,
    save_state,
    scoped,
    select_identity_keys,
    verify_claim,
)
from ._wiki_catalog_windows import (
    WindowMaterial,
    read_content_window,
    statement_expression,
    verify_page,
    verified_native_root,
)
from .graph_snapshot import _display_name, _eligible_projections, claim_type_topic_name
from .models import (
    AcceptedKnowledgeIdentityKey,
    AcceptedKnowledgeRevision,
    BrainClaim,
    BrainPage,
    BrainPageEdit,
    BrainPageRevision,
    BrainReviewDecision,
    Brief,
    KnowledgeAccessReceipt,
    KnowledgeRevision,
    Playbook,
)
from .object_types import (
    CAUSE_UNMAPPED,
    ClassificationReport,
    UNMAPPED,
    classify_catalog_kind,
    load_organization_labels,
)
from .services import KnowledgeNotFound, KnowledgeRequestContext
from .wiki import _snapshot_slug_for
from .wiki_catalog_contracts import _CatalogEvent as Event

logger = logging.getLogger(__name__)


def entry_for(
    key: str,
    title: str,
    authority: wire.AuthorityKind,
    revision: wire.RevisionRef,
    updated: datetime | None,
    *,
    as_of: datetime | None = None,
    slug: str | None = None,
    kind: str = "unclassified",
    folder: str = "",
    authored: str = "not_applicable",
    vocabulary: Mapping[str, str] | None = None,
    report: ClassificationReport | None = None,
    roles: list[Mapping[str, Any]] | None = None,
    role_provenance: wire.RoleProvenance | None = None,
) -> wire.CatalogEntry:
    # One bridge from a provider label to the closed content taxonomy. A label
    # that resolves through nothing is *reported*, not folded into unclassified:
    # ``report`` keeps that count apart from a page that genuinely needs a home.
    classification = classify_catalog_kind(kind, vocabulary)
    if report is not None:
        report.observe(kind, classification)
    business = "unclassified" if classification.kind == UNMAPPED else classification.kind
    # A native page's own type travels beside the content taxonomy: an ``icp`` page is an
    # unclassified *content* kind and a Market-typed *Brain* page at once, and those are
    # two answers, not a disagreement. No other authority carries a page type.
    brain_type = brain_type_for(kind) if authority == "native_brain" else None
    basis = (
        "domain_identity"
        if authority in ("accepted_claims", "governed_document")
        else "explicit_native_type" if authority == "native_brain" else "not_recorded"
    )
    classified = business != "unclassified" or bool(folder) or brain_type is not None
    wire_roles = (
        [
            {key_: entry[key_] for key_ in ("role", "status", "valid_from", "valid_to", "source_ref") if key_ in entry}
            for entry in roles
        ]
        if roles is not None
        else None
    )
    return wire.CatalogEntry.model_validate(
        {
            "page_key": key,
            "subject_slug": slug,
            "title": title,
            "authority_kind": authority,
            "revision": revision,
            "updated_at": updated,
            "as_of": as_of,
            "matched_fields": [],
            "excerpt": None,
            "classification": {
                "type": business,
                "basis": basis,
                "reference": revision if basis != "not_recorded" else None,
                "roles": wire_roles,
                "role_provenance": role_provenance,
                "brain_type": brain_type,
                "filing": {
                    "state": "classified" if classified else "needs_home",
                    "folder": folder or None,
                    "basis": (
                        "native_folder"
                        if folder
                        else "native_type" if brain_type is not None else
                        "domain_identity" if classified else "not_recorded"
                    ),
                },
            },
            "eligibility": {
                "library_readable": True,
                "canonical_claim_context": authority == "accepted_claims",
                "authored_context": authored,
                "authority_label": authority.replace("_", " "),
            },
        }
    )


def verified_entry(
    context: KnowledgeRequestContext,
    page: VerifiedPage,
    *,
    meta: ClaimMeta | None = None,
    name_row: dict[str, str] | None = None,
    vocabulary: Mapping[str, str] | None = None,
    report: ClassificationReport | None = None,
) -> wire.CatalogEntry:
    """The one entry a verified page contributes, from rows already read when given.

    ``meta`` and ``name_row`` are a batch read the scan already holds for this page:
    the member it verified and the same revision row the single-page read would
    fetch. They are only usable for the current selection -- a historical revision
    was verified against its own metadata -- and a missing row still falls back to
    the query, so a shared read can never be *stale* about which revision is shown.
    """
    if isinstance(page.displayed_revision, wire.DerivedRevision):
        return entry_for(
            page.page_key,
            claim_type_topic_name(page.page_key.split(":", 1)[1]),
            "derived_view",
            page.displayed_revision,
            None,
            as_of=page.displayed_revision.as_of,
            kind="concept",
            vocabulary=vocabulary,
            report=report,
        )
    if page.authority == "accepted_claims":
        historical = isinstance(page.displayed_revision, wire.AcceptedClaim)
        current_selection = not historical and page.selected_id == page.current_id
        meta = (meta if current_selection else None) or claim_metadata(
            context, page.selected_id, historical=historical
        )
        if meta is None:
            raise KnowledgeNotFound("Page unavailable")
        names = ("name", "title", "subject_id")
        row = (
            name_row
            if (current_selection and name_row is not None)
            else (
                scoped(AcceptedKnowledgeRevision, context)
                .filter(id=page.selected_id)
                .annotate(
                    **{
                        f"name_{key}": Substr(KeyTextTransform(key, "payload"), 1, 255)
                        for key in names
                    }
                )
                .values(*(f"name_{key}" for key in names))
                .first()
            )
        )
        title = _display_name({key: row[f"name_{key}"] for key in names}, meta.subject)
        return entry_for(
            public_key(page.page_key, page.root_id),
            title,
            page.authority,
            page.displayed_revision,
            meta.created_at,
            as_of=meta.as_of,
            kind=meta.kind,
            vocabulary=vocabulary,
            report=report,
            roles=[role.model_dump() for role in page.roles] if page.roles else None,
            role_provenance=page.role_provenance,
        )
    info = (
        document_root(context, page.selector, selected=True)
        if page.authority == "governed_document"
        else verified_native_root(context, page) or root(context, Selector(page_key=page.page_key))
    )
    authored = "not_applicable"
    if page.authority == "authored_article":
        agent = (
            scoped(KnowledgeAccessReceipt, context)
            .filter(
                operation="publish",
                target_revision_id=page.selected_id,
                metadata__saved_by_kind="agent",
            )
            .exists()
        )
        authored = "agent_approval_required" if agent else "eligible"
        if page.selected_id != page.current_id:
            row = (
                scoped(KnowledgeRevision, context)
                .filter(id=page.selected_id)
                .annotate(
                    title=Substr(KeyTextTransform("title", "payload"), 1, 200),
                    as_of=F("observed_at"),
                )
                .values("title", "created_at", "as_of")
                .first()
            )
            info = info.model_copy(update=row)
    elif page.authority == "native_brain" and page.selected_id != page.root_id:
        row = (
            scoped(BrainPageRevision, context)
            .filter(id=page.selected_id, page_id=page.root_id)
            .values("title", "as_of", "created_at")
            .first()
        )
        info = info.model_copy(update={**row, "updated_at": row["created_at"]})
    return entry_for(
        page.page_key,
        info.title,
        page.authority,
        page.displayed_revision,
        info.updated_at or info.created_at,
        as_of=info.as_of,
        slug=info.slug,
        kind=info.kind,
        folder=info.folder,
        authored=authored,
        vocabulary=vocabulary,
        report=report,
        roles=info.roles,
    )


def library_physical_guard(context: KnowledgeRequestContext):
    identity = (
        scoped(BrainPage, context)
        .filter(status="accepted")
        .order_by("id")
        .values_list("id", flat=True)
        .first()
    )
    return physical_guard(context, identity) if identity else None


@dataclass(frozen=True)
class Population:
    """One source of pages, and the single authority it can produce.

    The phase ids are fixed here and never renumbered: ``Progress.phase`` names one of
    them, so a continuation written by an older deploy still names the population it
    was in. The order a read visits them in is separate, and derived from the query.
    """

    phase: int
    authority: wire.AuthorityKind
    #: The page-key prefix ``next_identity`` composes; empty for the claim-key walk.
    prefix: str
    #: The column this population's own identity is read from. ``None`` for the claim
    #: population, whose identity is the accepted-claim key walk itself.
    identity: str | None


POPULATION_CLAIMS = 0
POPULATION_ARTICLES = 1
POPULATION_NATIVE = 2
POPULATION_PLAYBOOKS = 3
POPULATION_BRIEFS = 4
#: No population remains. A read is complete exactly when its progress reaches this.
POPULATIONS_DONE = 5

#: The one place a population's authority is written down. A brief is a
#: ``governed_document`` too -- it is read through the same document window -- so the
#: two document populations answer one authority while staying separate positions.
POPULATIONS: Mapping[int, Population] = {
    POPULATION_CLAIMS: Population(POPULATION_CLAIMS, "accepted_claims", "", None),
    POPULATION_ARTICLES: Population(
        POPULATION_ARTICLES, "authored_article", "article:", "knowledge_object__source_ref"
    ),
    POPULATION_NATIVE: Population(POPULATION_NATIVE, "native_brain", "brain:", "id"),
    POPULATION_PLAYBOOKS: Population(
        POPULATION_PLAYBOOKS, "governed_document", "playbook:", "slug"
    ),
    POPULATION_BRIEFS: Population(POPULATION_BRIEFS, "governed_document", "motion_brief:", "brief_ref"),
}

#: The reading order when the person names no authority: the pages a person writes and
#: accepts first, the imported entity population last. A library's imported records can
#: outnumber its curated pages by hundreds to one -- one tenant holds about 33,000
#: accepted-claim pages against 211 curated Brain pages -- so the order a person's own
#: pages arrive in is the difference between finding them and never reaching them.
DEFAULT_POPULATION_ORDER: tuple[int, ...] = (
    POPULATION_NATIVE,
    POPULATION_ARTICLES,
    POPULATION_PLAYBOOKS,
    POPULATION_BRIEFS,
    POPULATION_CLAIMS,
)


def population_order(query: wire.CatalogQuery) -> tuple[int, ...]:
    """The populations one query visits, in the order it visits them.

    An authority filter selects the populations that can produce that authority, so an
    excluded population is never verified and then discarded. ``classification``,
    ``filing`` and ``folder`` are not pushed down: their value comes from the page's own
    kind, folder and roles, which no population decides.
    """
    if query.authority is None:
        return DEFAULT_POPULATION_ORDER
    return tuple(
        population
        for population in DEFAULT_POPULATION_ORDER
        if POPULATIONS[population].authority == query.authority
    )


def begin_population(query: wire.CatalogQuery) -> Progress:
    """A fresh cursor at the first population this query visits.

    The first phase has to be a phase the order contains: a claim-phase default under an
    order that does not visit claims would answer "complete, no entries" without reading
    anything, which is the defect this walk exists to remove, in a new shape.
    """
    order = population_order(query)
    return Progress(order=order, phase=order[0] if order else POPULATIONS_DONE)


def population_remaining(progress: Progress) -> bool:
    """True while ``progress`` is inside a population this read visits."""
    return progress.phase in progress.order


def advance_population(progress: Progress) -> None:
    """Move to the next population this read visits, or to :data:`POPULATIONS_DONE`."""
    order = progress.order
    position = order.index(progress.phase) + 1 if progress.phase in order else len(order)
    progress.phase = order[position] if position < len(order) else POPULATIONS_DONE
    progress.after = ""


def page_type_rank() -> Case:
    """The reading rank of a native page's own type, as one expression.

    A page whose type the catalog does not declare sorts after every typed page, which
    is why the default is the size of the rank table rather than a null.
    """
    return Case(
        *(When(page_type=key, then=Value(rank)) for key, rank in PAGE_TYPE_RANK.items()),
        default=Value(len(PAGE_TYPE_RANK)),
        output_field=IntegerField(),
    )


def native_rows(context: KnowledgeRequestContext, progress: Progress):
    """Accepted native pages, in the order a person reads them.

    Typed pages lead -- the 27 ``PAGE_CATALOG`` types in catalog order -- and every page
    of a type the catalog does not declare follows. Reading order is ``(rank, title,
    id)``, and the continuation position is the last delivered page's id: the anchor row
    is read back for its own rank and title, because a page title is content and a
    continuation token carries positions, ids and hashes rather than content.
    """
    rows = (
        scoped(BrainPage, context)
        .filter(status="accepted", source_projection_id__isnull=True)
        .exclude(page_type__in=("index", "outcome"))
        .annotate(_catalog_rank=page_type_rank())
    )
    if not progress.after:
        return rows.order_by("_catalog_rank", "title", "id")
    anchor = rows.filter(id=progress.after).values("_catalog_rank", "title").first()
    if anchor is None:
        # The page this continuation had reached left the population between windows.
        # Every guarded Brain table bumps the library fingerprint on any write, so this
        # is the same refusal a library that moved gets from ``load_state``.
        raise CatalogChanged("Library changed; refresh the read")
    return rows.filter(
        Q(_catalog_rank__gt=anchor["_catalog_rank"])
        | Q(_catalog_rank=anchor["_catalog_rank"], title__gt=anchor["title"])
        | Q(_catalog_rank=anchor["_catalog_rank"], title=anchor["title"], id__gt=progress.after)
    ).order_by("_catalog_rank", "title", "id")


def population_rows(context: KnowledgeRequestContext, population: Population, progress: Progress):
    """One population's rows, in the order this read delivers them."""
    if population.phase == POPULATION_NATIVE:
        return native_rows(context, progress)
    rows = (
        article_rows(context)
        if population.phase == POPULATION_ARTICLES
        else document_rows(context, population.phase == POPULATION_BRIEFS)
    )
    if progress.after:
        rows = rows.filter(id__gt=progress.after)
    return rows.order_by("id")


def next_identity(context: KnowledgeRequestContext, progress: Progress) -> tuple[str, str] | None:
    """Metadata only; an unfinished source retains this position until verification ends."""
    while population_remaining(progress):
        population = POPULATIONS[progress.phase]
        if population.identity is None:
            key = next_indexed_identity(context, progress.after)
            if key:
                return key, key
        else:
            row = (
                population_rows(context, population, progress)
                .values_list("id", population.identity)
                .first()
            )
            if row:
                return population.prefix + str(row[1]), str(row[0])
        advance_population(progress)
    return None


def authorized_library_empty(context: KnowledgeRequestContext) -> bool:
    """True only when no authority can contribute a page to the authorized library.

    The five probes mirror the population phases ``next_identity`` walks, as
    existence reads rather than an identity-key walk. Recent changes are read
    from an event ledger that is not the library: an organization can hold many
    events for pages this reader can never show, and enumerating them to reject
    each one is what turned an empty authorized set into a twelve-second page and
    a continuation that never reached content. A non-empty answer here is not a
    promise that an event is authorized; it only means the ledger still has a
    library to be authorized against.

    The legs run cheapest first so a common non-empty library answers after one
    or two reads and never pays the claim-eligibility predicate that
    ``next_indexed_identity`` documents as planner-sensitive (4-8 s on 120k
    revisions). The claim leg is ``next_indexed_identity`` itself, the catalog's
    own phase-0 population read, so it cannot disagree with the population and
    its cost profile is the known one. Source-backed accepted pages are excluded
    from the native leg because rank-2 verification rejects them and the catalog
    never counts them; including them would make an empty library look
    non-empty and send the answer back into the ledger walk this guard exists to
    avoid. A brief cannot exist without an active playbook, so the playbook leg
    answers for both document authorities. ``CATALOG_RECENT_REVISIONS`` is
    ``None`` today; if that window is ever set, ``next_indexed_identity`` would
    apply it while the event ledger does not, so this claim leg must not prove
    emptiness in that mode.
    """
    if article_rows(context).exists():
        return False
    if (
        scoped(BrainPage, context)
        .filter(status="accepted", source_projection_id__isnull=True)
        .exclude(page_type__in=("index", "outcome"))
        .exists()
    ):
        return False
    if document_rows(context).exists():
        return False
    return next_indexed_identity(context, "") is None


def filtered(entry: wire.CatalogEntry, query: wire.CatalogQuery) -> bool:
    filing = entry.classification.filing
    return not (
        (query.authority and query.authority != entry.authority_kind)
        or (query.classification and query.classification != entry.classification.type)
        or (query.filing == "needs_home" and filing.state != "needs_home")
        or (query.filing == "filed" and filing.state != "classified")
        or (
            query.filing == "native_folder"
            and (entry.authority_kind != "native_brain" or filing.folder != query.folder)
        )
    )


def text_match(rows, expression, query: str, budget: Budget) -> str | None:
    if not budget.take():
        return None
    rows = rows.annotate(_catalog_search=Lower(expression))
    if query:
        rows = rows.filter(_catalog_search__contains=Lower(Value(query)))
    row = (
        rows.annotate(
            _catalog_excerpt=Substr(
                expression,
                Greatest(Value(1), StrIndex(Lower(expression), Lower(Value(query))) - 80),
                240,
            )
        )
        .values_list("_catalog_excerpt", flat=True)
        .first()
    )
    if row is not None:
        budget.text_bytes -= len(row.encode("utf-8"))
    return row


def match_page(
    context: KnowledgeRequestContext,
    page: VerifiedPage,
    query: wire.CatalogQuery,
    progress: Progress,
    budget: Budget,
    *,
    meta: ClaimMeta | None = None,
    name_row: dict[str, str] | None = None,
    excerpts: dict[uuid.UUID, str | None] | None = None,
    vocabulary: Mapping[str, str] | None = None,
    report: ClassificationReport | None = None,
) -> wire.CatalogEntry | None:
    entry = verified_entry(
        context,
        page,
        meta=meta,
        name_row=name_row,
        vocabulary=vocabulary,
        report=report,
    )
    if not filtered(entry, query):
        return None
    q = query.q.strip()
    title = bool(q and q.lower() in entry.title.lower())
    excerpt = None
    if page.authority == "accepted_claims":
        # Without search text the excerpt is the verified member's own statement, read
        # by id. Matching by key re-derives the identity key for every revision of the
        # organization (3.2 s per entry measured); only a search has to look across
        # members, so only a search keeps the key match.
        if not q and excerpts is not None and page.selected_id in excerpts:
            # The same fragment the single-page read returns, already read once for the
            # batch; a revision the batch did not see still falls back to its own read.
            excerpt = excerpts[page.selected_id]
        else:
            members = identity_rows(context, indexed=bool(q))
            excerpt = text_match(
                (
                    members.filter(_key=page.page_key) if q else members.filter(id=page.selected_id)
                ).order_by("id"),
                statement_expression(),
                q,
                budget,
            )
    elif page.authority == "authored_article":
        excerpt = text_match(
            article_rows(context).filter(id=page.selected_id),
            KeyTextTransform("body", "payload"),
            q,
            budget,
        )
    elif page.authority == "native_brain":
        excerpt = text_match(
            scoped(BrainPage, context).filter(id=page.root_id), F("body"), q, budget
        )
        if excerpt is None:
            excerpt = text_match(
                scoped(BrainClaim, context)
                .filter(page_id=page.root_id, status="accepted")
                .order_by("id"),
                F("text"),
                q,
                budget,
            )
    else:
        delivery = progress.reader
        if not isinstance(delivery, DeliveryProgress):
            raise ValueError("Document search position required")
        while budget.rows and budget.text_bytes >= 4:
            material = read_content_window(context, delivery, budget)
            content = material.content
            if not isinstance(content, wire.DocumentContent):
                raise TypeError("Document search content required")
            for item in content.components:
                offset = item.text.lower().find(q.lower()) if q else 0
                if item.availability == "available" and (not q or offset >= 0):
                    excerpt = item.text[max(0, offset - 80) : max(0, offset - 80) + 240]
                    break
            if excerpt is not None or material.complete:
                progress.matched = True
                break
            if content.components and not content.components[-1].text_span.complete:
                delivery.offset -= min(len(q) - 1, len(content.components[-1].text))
        if not progress.matched:
            return None
    if q and not title and excerpt is None:
        return None
    fields = (["title"] if title else []) + (["body"] if q and excerpt is not None else [])
    return entry.model_copy(update={"matched_fields": fields, "excerpt": excerpt})


#: Identities whose material one statement reads. One identity key per statement made
#: every page re-read its own member set, title and excerpt -- 440 statements and 6.9 s
#: for one 35-entry answer -- so the scan reads those shapes for a batch instead. The
#: keys themselves come from ``indexed_identity_keys``, the key-index walk, not from a
#: DISTINCT over every eligible claim row: that shape cannot stop at N keys and planned
#: a Nested Loop with a join filter (4.0 s at 17,876 keys on the deployed cell). Nothing
#: is *decided* in bulk: every page is still verified on its own, against the same
#: authorized rows.
POPULATION_BATCH = 48


@dataclass
class PopulationMaterial:
    """What a batch of identities needs, read before the first of them is verified.

    Operation-local by construction: a metadata read retains its unfinished batch
    across scan windows; ordinary scans create and drop it. It therefore
    can never outlive the authority read that filled it, and it is never persisted in
    a continuation token. A page resumed mid-verification reads its own material,
    because only a fresh page can use a batch read.
    """

    context: KnowledgeRequestContext | None = None
    alias: str | None = None
    query_hash: str | None = None
    phase: int = 0
    cursor: str = ""
    candidate_scan: CandidateScan | None = None
    pending_selection: CandidateSelection | None = None
    candidates: list[tuple[str, str]] = field(default_factory=list)
    index: int = 0
    members: dict[str, list[ClaimMeta]] = field(default_factory=dict)
    evidence: dict[uuid.UUID, list[uuid.UUID] | None] = field(default_factory=dict)
    meta_by_id: dict[uuid.UUID, ClaimMeta] = field(default_factory=dict)
    names: dict[uuid.UUID, dict[str, str | None]] = field(default_factory=dict)
    excerpts: dict[uuid.UUID, str | None] = field(default_factory=dict)

    def exhausted(self) -> bool:
        return self.index >= len(self.candidates)

    def take(self) -> tuple[str, str] | None:
        if self.exhausted():
            return None
        candidate = self.candidates[self.index]
        self.index += 1
        return candidate


def load_population_material(
    context: KnowledgeRequestContext,
    query: wire.CatalogQuery,
    progress: Progress,
    material: PopulationMaterial,
    budget: Budget,
    *,
    metadata_only: bool = False,
) -> bool:
    """Read the next batch of accepted-claim identities and their pages' material.

    Phase 0 is the population a library is mostly made of, and the one that made a
    single answer hundreds of statements: a key per identity, then a member
    enumeration, a member's metadata, its title row and its excerpt per page. Those
    are the same reads for a batch of keys, so they run once per batch -- through
    ``claim_metadata_rows`` and the same authority-filtered queries a single page uses,
    so a shared read cannot see a row the page read would hide.
    """
    if progress.phase != POPULATION_CLAIMS:
        return False
    # A batch is a read, not a position. The scan resumes from the cursor the token
    # already carries, exactly as the one-identity read does; without it every
    # continuation restarts the population at its first key, so page two repeats
    # page one and the count sweep counts those pages twice.
    start = material.cursor or progress.after
    proofs = operation_proofs(context) if metadata_only else None
    if proofs is None and (material.candidate_scan is not None or material.pending_selection is not None):
        raise CatalogChanged("Candidate scan requires its metadata operation")
    if proofs is not None:
        scope = digest([query.model_dump(mode="json"), metadata_only])
        scan = material.candidate_scan or CandidateScan(proofs, scope, start)
        if scan.proofs is not proofs or scan.scope != scope:
            raise CatalogChanged("Candidate scan belongs to another read")
        selection = material.pending_selection
        if selection is None:
            selection = select_identity_keys(context, scan, scope, POPULATION_BATCH)
            material.pending_selection = selection
        elif selection.scan.proofs is not proofs or selection.scan.scope != scope:
            raise CatalogChanged("Candidate selection belongs to another read")
        keys = list(selection.keys)
    else:
        selection = None
        keys = indexed_identity_keys(context, start, POPULATION_BATCH)
    if not keys:
        return False
    # Publish only a fully loaded batch. A spent scan must retain its last
    # committed cursor so the next scan retries the same keys with a fresh budget.
    target = material
    material = PopulationMaterial()

    def publish() -> bool:
        if selection is not None:
            target.candidate_scan = selection.scan
            target.pending_selection = None
        if proofs is not None:
            for key, members in material.members.items():
                proofs.page_reads[proofs.key("current_page_members.v1", key)] = PageMemberRead(proofs.key("current_page_members.v1", key), tuple(members))
        target.phase = material.phase
        target.cursor = material.cursor
        target.candidates = material.candidates
        target.index = material.index
        target.members = material.members
        target.evidence = material.evidence
        target.meta_by_id = material.meta_by_id
        target.names = material.names
        target.excerpts = material.excerpts
        return True

    material.phase = 0
    material.cursor = keys[-1]
    material.candidates = [(key, key) for key in keys]
    material.index = 0
    material.members = {key: [] for key in keys}
    material.meta_by_id = {}
    material.names = {}
    material.excerpts = {}
    metadata = claim_metadata_rows(context, indexed=True).filter(_key__in=keys)
    if metadata_only:
        # Filter by concrete revision ids before running lineage predicates. A
        # key-only join can prove every tenant row before narrowing to this batch.
        candidate_pairs = list(
            scoped(AcceptedKnowledgeIdentityKey, context)
            .filter(identity_key__in=keys)
            .values_list("revision_id", "identity_key")[: budget.rows + 1]
        )
        if len(candidate_pairs) > budget.rows:
            budget.rows = 0
            return False
        revision_candidates = [revision for revision, _ in candidate_pairs]
        if proofs is not None:
            reads = predicate_material(context, revision_candidates)
            loaded_members = [reads[revision].model_copy(update={"key": key})
                              for revision, key in candidate_pairs if revision in reads]
            loaded_members.sort(key=lambda meta: (meta.key, meta.id))
        else:
            loaded_members = [ClaimMeta.model_validate(row) for row in
                              metadata.filter(id__in=revision_candidates)]
    else:
        loaded_members = [ClaimMeta.model_validate(row) for row in metadata]
    for meta in loaded_members:
        material.members[meta.key].append(meta)
        material.meta_by_id[meta.id] = meta
    budget.take(len(material.meta_by_id))
    if not material.meta_by_id:
        return publish()
    revision_ids = list(material.meta_by_id)
    material.evidence = evidence_index(
        context,
        [meta.source_revision_id for meta in material.meta_by_id.values()],
        budget,
    )
    material.names = {
        row["id"]: row
        for row in scoped(AcceptedKnowledgeRevision, context)
        .filter(id__in=revision_ids)
        .annotate(
            name_name=Substr(KeyTextTransform("name", "payload"), 1, 255),
            name_title=Substr(KeyTextTransform("title", "payload"), 1, 255),
            name_subject_id=Substr(KeyTextTransform("subject_id", "payload"), 1, 255),
        )
        .values("id", "name_name", "name_title", "name_subject_id")
    }
    if not metadata_only and not query.q.strip():
        # A search has to look across every member for its fragment; only the plain
        # read can take the first visible member's statement, which is what it shows.
        material.excerpts = {
            row["id"]: row["_catalog_excerpt"]
            for row in identity_rows(context)
            .filter(id__in=revision_ids)
            .order_by("id")
            .annotate(_catalog_excerpt=Substr(statement_expression(), 1, 240))
            .values("id", "_catalog_excerpt")
        }
        budget.take(len(material.excerpts))
        budget.text_bytes -= sum(
            len(value.encode("utf-8")) for value in material.excerpts.values() if value
        )
    return publish()


def count_page(progress: Progress, entry: wire.CatalogEntry) -> None:
    """One proved page counts once, for the consumer that asked and any it shares with."""
    progress.visible_hash = digest(
        [progress.visible_hash, entry.page_key, entry.revision.model_dump(mode="json")]
    )
    for tally, name in (
        (progress.counts, entry.authority_kind),
        (progress.classes, entry.classification.type),
        (progress.filing, entry.classification.filing.state),
    ):
        tally[name] = tally.get(name, 0) + 1


def scan_stop(
    progress: Progress, budget: Budget, found: int, limit: int, *, windowed: bool = False
) -> wire.EntriesStop:
    """Why a scan that ran to its own loop condition ended."""
    if not population_remaining(progress):
        return "recent_window_exhausted" if windowed else "library_exhausted"
    if found >= limit:
        return "limit_reached"
    if budget.expired():
        return "deadline_expired"
    return "budget_spent"


def scan_population(
    context: KnowledgeRequestContext,
    query: wire.CatalogQuery,
    progress: Progress,
    budget: Budget,
    limit: int,
    *,
    windowed: bool = False,
    counters: Progress | None = None,
    report: ClassificationReport | None = None,
    verified_pages: dict[str, VerifiedPage] | None = None,
    metadata_only: bool = False,
    material: PopulationMaterial | None = None,
) -> tuple[list[wire.CatalogEntry], wire.EntriesStop]:
    """Verified pages, read in batches, decided one page at a time.

    ``counters`` is a second consumer of the same verified pass -- the facet sweep --
    which counts every page this scan proves instead of walking the same pages again.
    Nothing about a page's authority changes: it is verified by ``verify_page`` with
    the rows the batch already read from the same authorized queries.
    """
    entries: list[wire.CatalogEntry] = []
    stop: wire.EntriesStop | None = None
    material = material if material is not None else PopulationMaterial()
    scope = digest([query.model_dump(mode="json"), metadata_only])
    alias = current_tenant_db_alias()
    if material.context is None:
        material.context, material.alias, material.query_hash = context, alias, scope
    elif (
        material.context is not context
        or material.alias != alias
        or material.query_hash != scope
    ):
        raise CatalogChanged("Population batch belongs to another read")
    if metadata_only and query.q.strip():
        raise ValueError("Metadata enumeration does not read content matches")
    if progress.order != population_order(query):
        # A token written under another order -- including one from before the order
        # existed, whose numeric phase named a different population -- cannot resume: it
        # would skip populations and then claim the library was walked.
        raise CatalogChanged("Library changed; refresh the read")
    # One read for the whole scan: the tenant's Level 2 labels are part of the
    # classification of every page, and resolving them per page would be an N+1.
    vocabulary = load_organization_labels(context.organization_id)
    while (
        population_remaining(progress)
        and budget.rows > 8
        and budget.text_bytes >= 1024
        and budget.pages > 0
        and not budget.expired()
        and len(entries) < limit
    ):
        candidate = None
        if progress.phase == POPULATION_CLAIMS and progress.reader is None:
            if material.exhausted():
                loaded = load_population_material(
                    context, query, progress, material, budget, metadata_only=metadata_only
                )
                if not loaded and budget.rows == 0:
                    # This is an unfinished batch, not EOF or a failed page.
                    break
                if budget.rows <= 8 or budget.expired():
                    break
                if (
                    not loaded
                    and material.pending_selection is not None
                    and not material.pending_selection.keys
                    and material.pending_selection.scan.exhausted
                ):
                    # The full predicate has exhausted the retained pair scan;
                    # do not start a second walk over its denied suffix.
                    advance_population(progress)
            candidate = material.take()
        if candidate is None:
            if (
                progress.phase == POPULATION_CLAIMS
                and progress.reader is not None
                and operation_proofs(context) is not None
            ):
                key = progress.reader.selector.page_key if isinstance(progress.reader, VerificationProgress) else progress.reader.verified.selector.page_key
                candidate = (key, key)
            else:
                candidate = next_identity(context, progress)
        if candidate is None:
            break
        key, after = candidate
        budget.take()
        budget.take_page()
        # Only a page that starts here can use the shared read; a page resumed
        # mid-verification continues from its own saved position.
        fresh = progress.reader is None
        if fresh:
            progress.reader = VerificationProgress(selector=Selector(page_key=key))
        shared = (
            material.members.get(key)
            if fresh and progress.phase == POPULATION_CLAIMS and material.phase == 0
            else None
        )
        if isinstance(progress.reader, VerificationProgress):
            # A shared batch is passed only where there is one: a page read, and every
            # non-claim authority, keeps the exact three-argument call it had.
            prepared = (
                {"members": shared, "evidence": material.evidence} if shared is not None else {}
            )
            try:
                page = verify_page(context, progress.reader, budget, **prepared)
            except KnowledgeNotFound:
                progress.after, progress.reader = after, None
                continue
            if page is None:
                progress.recheck_after = earlier(
                    progress.recheck_after, progress.reader.recheck_after
                )
                stop = "page_deferred"
                break
            progress.reader = DeliveryProgress(verified=page)
        page = progress.reader.verified
        progress.recheck_after = earlier(progress.recheck_after, page.recheck_after)
        if page.alias_from:
            progress.after, progress.reader = after, None
            continue
        if metadata_only:
            entry = verified_entry(
                context, page,
                meta=material.meta_by_id.get(page.selected_id) if shared is not None else None,
                name_row=material.names.get(page.selected_id) if shared is not None else None,
                vocabulary=vocabulary, report=report,
            )
            if not filtered(entry, query):
                entry = None
        else:
            entry = match_page(
                context,
                page,
                query,
                progress,
                budget,
                meta=material.meta_by_id.get(page.selected_id) if shared is not None else None,
                name_row=material.names.get(page.selected_id) if shared is not None else None,
                excerpts=material.excerpts if shared is not None else None,
                vocabulary=vocabulary,
                report=report,
            )
        if (
            not metadata_only
            and page.authority == "governed_document"
            and not progress.matched
            and filtered(
                verified_entry(context, page, vocabulary=vocabulary, report=report),
                query,
            )
        ):
            stop = "governed_document_held"
            break
        if entry is not None:
            if not budget.admit(entry):
                # Verification may be retained, but this candidate was not delivered.
                # Keep its ordering position and counters for the next response.
                break
            entries.append(entry)
            if verified_pages is not None:
                verified_pages[entry.page_key] = page
            count_page(progress, entry)
            if counters is not None:
                count_page(counters, entry)
        progress.after, progress.reader, progress.matched = after, None, False
    return entries, stop or scan_stop(progress, budget, len(entries), limit, windowed=windowed)


# The rail aborts a whole-library collection read at 15 s (WikiPanel's
# COLLECTION_READ_MS). One catalog answer therefore has to fit inside that
# window with room for transport, parsing and painting -- two seconds, not
# five, because the browser's own parse and render happen after the last byte.
#
# A scan bound alone could not promise that. The library fingerprint and the
# physical guard run before the scan and are re-checked after it, so a bound
# that started after that work let one answer cost the scan budget plus the
# whole-library overhead twice: at 7.5 s of overhead the answer measured 16.1 s
# and outlasted the read that asked for it. CATALOG_ANSWER_SECONDS is measured
# from the request's first statement and holds whatever the overhead is, and
# CATALOG_SCAN_SECONDS is the smallest window worth starting: below it the
# answer would carry no entries at all, so the closing check -- which costs
# another overhead -- is the work that gives way instead, because the saved
# token still carries the opening fingerprint that the next read compares
# against, and that read refuses a chain whose library moved.
#
# Worst case per answer: the answer bound, plus the count floor.
CATALOG_ANSWER_SECONDS = 13.0
CATALOG_SCAN_SECONDS = 1.0
# The longest one recent-changes work unit may hold the request. A unit is one
# checkpoint of ledger work: a handful of small statements that normally answer in
# milliseconds. It needs its own bound because a unit is atomic -- its savepoint
# rolls back when it yields -- so a unit that cannot finish inside the window records
# nothing at all, and the whole answer bound buys no progress. ``identity_rows``
# documents the claim-eligibility statement as planner-sensitive at 4-8 s on 120k
# revisions, so a unit is allowed more than that before it is called stuck; a bound at
# or below the statement cost would refuse work that does finish. Above it, waiting
# for the rest of the answer bound cannot change the outcome, so the answer stops
# there and says so instead of spending the bound to learn the same thing.
CATALOG_UNIT_SECONDS = 8.0
# How long the entry scan may run, measured from its own start. It is its own constant
# rather than the 4 s the library graph read shares (_wiki_catalog_sources), and it is
# not the whole answer bound: the scan is followed by the count sweep (at least
# CATALOG_COUNT_SECONDS) and by the closing check, which costs about what the opening
# work did, and a page that starts before the deadline finishes after it. On a
# 120k-revision organization (opening 2.2 s, closing 3.4 s, ~1 s per entry) a cap of
# the full bound answered in 16.0-16.2 s, past the rail's 15 s abort; 6.5 s answered in
# 15.2 and 12.5 s; 5.0 s answered in 12.2 and 12.9 s with 4 entries against 3 at 4 s.
CATALOG_REQUEST_SECONDS = 5.0
# The count sweep is bounded on its own, tight clock rather than "whatever the entries
# left". An exact count is a whole-library walk, and letting it hold the list answer
# open for the request bound is what made one page take seconds: the entries pass now
# proves 50 pages in about a quarter of a second, and the count is what remains
# between the list and the person reading it. It always advances -- a count that never
# moves leaves the rail's "Continue counts and filters" button doing nothing -- and
# continues on its own cursor, so a heavy library trades exactness now for a short
# answer, which is already how it reports a lower bound.
CATALOG_COUNT_SECONDS = 0.5


def catalog(
    context: KnowledgeRequestContext,
    query: wire.CatalogQuery,
    *,
    cursor: str | None = None,
    identity_format: IdentityFormat | None = None,
) -> wire.CatalogPage:
    started = time.monotonic()
    with read_leg(context), identity_scope(context, identity_format, token=cursor):
        opening = time.monotonic()
        guard, fp, qh = (
            library_physical_guard(context),
            fingerprint(context),
            digest(query.model_dump()),
        )
        if (
            operation_proofs(context) is None
            and sources.request_memo(context, "operation_proofs") is not None
        ):
            sources.begin_operation_proofs(context, fp)
        overhead = time.monotonic() - opening
        windowed = recent_window_truncated(context)
        previous = (
            load_state(context, cursor, query_hash=qh, current_fingerprint=fp) if cursor else None
        )
        if previous and (
            previous.operation not in ("catalog", "facets") or previous.physical_guard != guard
        ):
            raise CatalogChanged("Library changed; refresh the read")
        progress = (
            previous.progress if previous and previous.progress else begin_population(query)
        )
        facet_progress = (
            previous.facet_progress if previous and previous.facet_progress else begin_population(query)
        )
        if progress.order != population_order(query) or facet_progress.order != population_order(query):
            raise CatalogChanged("Library changed; refresh the read")
        position = (progress.phase, progress.after, facet_progress.phase, facet_progress.after)
        prepared = time.monotonic() - started
        # Both scans stop here. When the closing check fits in the answer bound it
        # keeps its reserve -- the opening work again, because it does the same
        # aggregate and the same guard -- and a library no heavier than that is
        # answered exactly as before, bounded by CATALOG_REQUEST_SECONDS instead.
        closing_at = started + CATALOG_ANSWER_SECONDS - prepared
        verify_closing = closing_at >= time.monotonic() + CATALOG_SCAN_SECONDS
        ceiling = closing_at if verify_closing else started + CATALOG_ANSWER_SECONDS
        budget = Budget()
        budget.deadline = min(time.monotonic() + CATALOG_REQUEST_SECONDS, ceiling)
        # One verified pass serves both consumers. Every page the entries scan proves
        # is counted for the facet sweep too, so the sweep resumes where that pass
        # stopped instead of walking the same pages a second time. Sharing is only
        # sound while the two cursors agree: a count a previous continuation carried
        # further must not count a page this answer counts again.
        report = ClassificationReport()
        sharing = (facet_progress.phase, facet_progress.after) == (
            progress.phase,
            progress.after,
        )
        if previous and previous.operation == "facets":
            entries, entries_stop = [], "facets_continuation"
        else:
            entries, entries_stop = scan_population(
                context,
                query,
                progress,
                budget,
                query.limit,
                windowed=windowed,
                counters=facet_progress if sharing else None,
                report=report,
            )
        if sharing:
            facet_progress.phase, facet_progress.after = progress.phase, progress.after
        # The count sweep gets its own tight window rather than whatever the entries
        # left. An exact count is a whole-library walk and letting it hold the answer
        # open for the request bound is what made one page take seconds. It is still
        # clamped to the same ceiling the entries scan obeys: a fresh window measured
        # from *now* ran past it, because it started after the opening work and after
        # the entries -- one answer then cost the entries budget, the opening work and
        # this window on top. It always advances, and when a previous answer carried
        # it further it continues on its own cursor.
        budget.deadline = min(time.monotonic() + CATALOG_COUNT_SECONDS, ceiling)
        if budget.deadline <= time.monotonic():
            # The entries already reached the ceiling, so there is no window left to
            # share. The count still advances, inside the margin CATALOG_ANSWER_SECONDS
            # leaves for it (see answer_ceiling in the transport tests).
            budget.deadline = time.monotonic() + CATALOG_COUNT_SECONDS
        scan_population(context, query, facet_progress, budget, 1000, windowed=windowed)
        # Nothing was scanned, so there is no window to prove consistent. The token
        # still carries the opening fingerprint, which is what the next read
        # compares against, so the closing aggregate is spent only when a page
        # actually entered the answer -- and only when it fits (verify_closing).
        scanned = (
            progress.phase,
            progress.after,
            facet_progress.phase,
            facet_progress.after,
        ) != position
        closing_check: wire.ClosingCheck = "skipped_nothing_scanned"
        # The reserve was decided before the scan; the scan then spent what it actually
        # spent, and one count page can cost more than the window it started in. So the
        # only question worth asking at the moment of spending is whether the check
        # still finishes inside the answer bound -- an answer that outlasts its own
        # bound is the stall the bound exists to prevent.
        if (
            scanned
            and verify_closing
            and time.monotonic() + prepared <= started + CATALOG_ANSWER_SECONDS
        ):
            if fingerprint(context) != fp or library_physical_guard(context) != guard:
                raise CatalogChanged("Library changed; refresh the read")
            closing_check = "verified"
        elif scanned:
            # Reported, never silent: the page carries no proof that the library held
            # still across this scan, and the log says so at WARNING.
            closing_check = "skipped_over_bound"
        complete = not population_remaining(progress)
        facets_complete = not population_remaining(facet_progress)
        # A window is never a whole-library count: the facet rows below stay exact for
        # the pages that were loaded, and these two say the library total is unknown.
        library_counted = facets_complete and not windowed
        recent_window = (
            wire.RecentWindow(
                revisions_considered=sources.CATALOG_RECENT_REVISIONS,
                older_revisions_not_loaded=True,
            )
            if windowed
            else None
        )
        private = PrivateState(
            operation="catalog",
            query_hash=qh,
            grants_hash=digest(sorted(context.access_grants)),
            fingerprint=fp,
            physical_guard=guard,
            progress=progress,
            facet_progress=facet_progress,
            recheck_after=earlier(progress.recheck_after, facet_progress.recheck_after),
        )
        token, receipt = save_state(context, private, count=len(entries))
        facet_token = None
        if not facets_complete:
            facet_token, _ = save_state(context, private.model_copy(update={"operation": "facets"}))

        def facets(counts: dict[str, int]) -> list[wire.FacetRow]:
            return [
                wire.FacetRow(
                    key=key,
                    label=key.replace("_", " "),
                    count=count,
                    count_basis="exact" if facets_complete else "lower_bound",
                )
                for key, count in sorted(counts.items())
            ]

        authorities = facets(facet_progress.counts)
        elapsed = time.monotonic() - started
        # A deadline that leaves no entry, or a closing check the bound could not pay
        # for, is a degraded answer: it is logged at WARNING, not as routine traffic.
        degraded = closing_check == "skipped_over_bound" or (
            not entries and entries_stop == "deadline_expired"
        )
        # Two different unclassified causes, reported apart. ``needs_home`` is a
        # page with no kind or folder; ``unmapped`` is a defect where the page's
        # provider label resolves through nothing this organization declared.
        if report.unmapped:
            logger.warning(
                "catalog classification: %d entries unclassified because their object_type"
                " is unmapped (%s); %d genuinely need a home; %d mapped",
                report.unmapped,
                ", ".join(sorted(report.unmapped_values)) or "blank",
                report.needs_home,
                report.mapped,
            )
        logger.log(
            logging.WARNING if degraded else logging.INFO,
            "catalog answer overhead_seconds=%.3f elapsed_seconds=%.3f bound_seconds=%.3f "
            "closing_check=%s entries=%d entries_stop=%s",
            overhead,
            elapsed,
            CATALOG_ANSWER_SECONDS,
            closing_check,
            len(entries),
            entries_stop,
        )
        return wire.CatalogPage(
            entries=entries,
            answer_bound=wire.CatalogAnswerBound(
                bound_seconds=CATALOG_ANSWER_SECONDS,
                elapsed_seconds=elapsed,
                overhead_seconds=overhead,
                closing_check=closing_check,
                entries_stop=entries_stop,
                recent_window=recent_window,
            ),
            counts=wire.CatalogCounts(
                library_pages=sum(facet_progress.counts.values()) if library_counted else None,
                counts_complete=library_counted,
                by_authority=authorities,
            ),
            pagination=wire.CatalogPagination(
                limit=query.limit, next_cursor=None if complete else token, complete=complete
            ),
            read_state=collection_state(
                token, facet_progress.visible_hash or digest([]), "catalog", qh
            ),
            receipt=receipt,
            facets=wire.CatalogFacets(
                basis_hash=qh,
                classifications=facets(facet_progress.classes),
                authorities=authorities,
                filing=facets(facet_progress.filing),
                complete=facets_complete,
                next_cursor=facet_token,
            ),
        )


def next_legacy_identity(
    context: KnowledgeRequestContext, progress: Progress
) -> tuple[str, str] | None:
    """Identity metadata only; hidden siblings affect slugs without disclosing their titles."""
    eligible = _eligible_projections(context, using=current_tenant_db_alias())
    while progress.phase < 5:
        if progress.phase == 0:
            rows = identity_rows(context, projections=eligible)
            if progress.after:
                rows = rows.filter(_key__gt=progress.after)
            key = rows.order_by("_key").values_list("_key", flat=True).distinct().first()
            if key:
                restricted = (
                    identity_rows(context, projections=eligible.exclude(required_access_grants=[]))
                    .filter(_key=key)
                    .exists()
                )
                slug = _snapshot_slug_for(
                    key, "", restricted_entity_keys=frozenset([key]) if restricted else frozenset()
                )
        else:
            brief, derived = progress.phase == 2, progress.phase > 2
            field = (
                ("claim_type" if progress.phase == 3 else "projection__object_type")
                if derived
                else ("brief_ref" if brief else "slug")
            )
            rows = (
                identity_rows(context, projections=eligible)
                if derived
                else document_rows(context, brief)
            )
            if progress.after:
                rows = rows.filter(**{field + "__gt": progress.after})
            fields = [field] if derived else [field, "playbook__title" if brief else "title"]
            row = rows.order_by(field).values(*fields).distinct().first()
            key = (
                (
                    f"{field.removeprefix('projection__')}:{row[field]}"
                    if derived
                    else f"motion_brief:{row[field]}" if brief else f"playbook:{row[field]}"
                )
                if row
                else None
            )
            if key:
                title = (
                    ""
                    if derived
                    else (f"Motion brief — {row['playbook__title']}" if brief else row["title"])
                )
                slug = _snapshot_slug_for(key, title, restricted_entity_keys=frozenset())
        if key:
            progress.after = key if progress.phase == 0 else str(row[field])
            return key, slug
        progress.phase, progress.after = progress.phase + 1, ""
    return None


class EventState(PrivateState):
    after_time: datetime | None = None
    after_rank: int = -1
    after_id: uuid.UUID | None = None
    active: Event | None = None
    verification: VerificationProgress | None = None
    claim: ClaimProgress | None = None
    native_page: str | None = None
    native_current: uuid.UUID | None = None


class AcceptedEventProgress(wire.Closed):
    stage: Literal["candidate", "historical", "current"] = "candidate"
    after_time: datetime | None = None
    after_id: uuid.UUID | None = None
    id: uuid.UUID | None = None
    projection_id: uuid.UUID | None = None
    created_at: datetime | None = None


class EventCandidateStep(wire.Closed):
    ready: bool
    event: Event | None = None


def accepted_event_step(
    context: KnowledgeRequestContext, state: EventState, progress: AcceptedEventProgress
) -> EventCandidateStep:
    """One query per checkpoint; rejected raw rows are progress, never EOF."""
    if progress.stage == "candidate":
        rows = scoped(AcceptedKnowledgeRevision, context)
        after_time = progress.after_time or state.after_time
        after_id = progress.after_id if progress.after_time else state.after_id
        after_rank = 0 if progress.after_time else state.after_rank
        if after_time:
            condition = Q(created_at__lt=after_time)
            if after_rank < 0:
                condition |= Q(created_at=after_time)
            elif after_rank == 0 and after_id:
                condition |= Q(created_at=after_time, id__gt=after_id)
            rows = rows.filter(condition)
        row = rows.order_by("-created_at", "id").values("id", "projection_id", "created_at").first()
        if row is None:
            return EventCandidateStep(ready=True)
        progress.id, progress.projection_id, progress.created_at = (
            row["id"], row["projection_id"], row["created_at"]
        )
        progress.stage = "historical"
        return EventCandidateStep(ready=False)
    if progress.id is None or progress.projection_id is None or progress.created_at is None:
        raise CatalogChanged("Missing accepted event candidate")
    if progress.stage == "historical":
        eligible = identity_rows(context, historical=True).filter(id=progress.id).exists()
        if eligible:
            progress.stage = "current"
            return EventCandidateStep(ready=False)
        key = None
    else:
        key = (
            identity_rows(context).filter(projection_id=progress.projection_id)
            .values_list("_key", flat=True).first()
        )
    if key:
        return EventCandidateStep(
            ready=True,
            event=Event(
                id=progress.id, created_at=progress.created_at, rank=0, page_key=key,
                revision=wire.AcceptedClaim(revision_id=progress.id), actor=None,
            ),
        )
    progress.after_time, progress.after_id = progress.created_at, progress.id
    progress.id, progress.projection_id, progress.created_at = None, None, None
    progress.stage = "candidate"
    return EventCandidateStep(ready=False)


def event_candidate(
    context: KnowledgeRequestContext,
    rank: int,
    *,
    after_time: datetime | None,
    after_rank: int,
    after_id: uuid.UUID | None,
    key: str | None = None,
    claim_id: uuid.UUID | None = None,
) -> Event | None:
    models = (AcceptedKnowledgeRevision, KnowledgeRevision, BrainPageRevision, Playbook, Brief)
    rows = scoped(models[rank], context)
    if rank == 0:
        rows = rows.filter(id__in=identity_rows(context, historical=True).values("id"))
        if claim_id:
            meta = claim_metadata(context, claim_id, historical=True)
            if meta is None:
                return None
            rows = rows.filter(projection_id=meta.projection_id)
    elif rank == 1:
        rows = rows.filter(
            knowledge_object_id__in=article_rows(context).values("knowledge_object_id")
        )
        if key:
            rows = rows.filter(knowledge_object__source_ref=key[8:])
    elif rank == 2 and key:
        rows = rows.filter(page_id=key[6:])
    elif rank == 3 and key:
        rows = rows.filter(slug=key[9:])
    elif rank == 4 and key:
        rows = rows.filter(brief_ref=key[13:])
    if after_time:
        condition = Q(created_at__lt=after_time)
        if rank > after_rank:
            condition |= Q(created_at=after_time)
        elif rank == after_rank and after_id:
            condition |= Q(created_at=after_time, id__gt=after_id)
        rows = rows.filter(condition)
    if rank == 2:
        rows = rows.annotate(
            edited=Exists(
                scoped(BrainPageEdit, context).filter(
                    revision_id=OuterRef("id"), page_id=OuterRef("page_id"), status="accepted"
                )
            ),
            accepted=Exists(
                scoped(BrainReviewDecision, context).filter(
                    revision_id=OuterRef("id"), page_id=OuterRef("page_id"), outcome="accepted"
                )
            ),
        )
    fields = ["id", "created_at"] + (
        ["projection_id"]
        if rank == 0
        else (
            ["revision_number", "knowledge_object__source_ref"]
            if rank == 1
            else (
                ["page_id", "version", "accepted_by", "edited", "accepted"]
                if rank == 2
                else ["slug", "revision"] if rank == 3 else ["brief_ref", "revision"]
            )
        )
    )
    row = rows.order_by("-created_at", "id").values(*fields).first()
    if row is None:
        return None
    reference: wire.RevisionRef
    if rank == 0:
        page_key = (
            identity_rows(context)
            .filter(projection_id=row["projection_id"])
            .values_list("_key", flat=True)
            .first()
        )
        reference = wire.AcceptedClaim(revision_id=row["id"])
    elif rank == 1:
        page_key = "article:" + row["knowledge_object__source_ref"]
        reference = wire.ArticleRevision(
            subject_key=page_key, revision_number=row["revision_number"]
        )
    elif rank == 2:
        page_key = f"brain:{row['page_id']}"
        reference = wire.NativeRevision(
            page_id=row["page_id"], revision_id=row["id"], version=row["version"]
        )
    else:
        page_key = f"playbook:{row['slug']}" if rank == 3 else f"motion_brief:{row['brief_ref']}"
        reference = wire.DocumentRevision(
            subject_key=page_key,
            document_kind="playbook" if rank == 3 else "motion_brief",
            revision=row["revision"],
        )
    if not page_key:
        return None
    native_change: wire.NativeEventKind = "native_revision_recorded"
    if rank == 2 and row["edited"] != row["accepted"]:
        native_change = "native_edited" if row["edited"] else "native_accepted"
    return Event(
        native_change=native_change,
        id=row["id"],
        created_at=row["created_at"],
        rank=rank,
        page_key=page_key,
        revision=reference,
        actor=row.get("accepted_by"),
    )


def derived_rows(context: KnowledgeRequestContext, key: str):
    prefix, _, value = key.partition(":")
    if prefix not in ("claim_type", "object_type") or not value:
        raise KnowledgeNotFound("Page unavailable")
    return identity_rows(context).filter(
        **{"claim_type" if prefix == "claim_type" else "_kind": value}
    )


def verify_derived(
    context: KnowledgeRequestContext, progress: VerificationProgress, budget: Budget
) -> VerifiedPage | None:
    if progress.selector.revision is not None:
        raise KnowledgeNotFound("Derived views have no immutable history")
    rows = derived_rows(context, progress.selector.page_key)
    progress.digest = progress.digest or digest(["derived_members.v1", progress.selector.page_key])
    while budget.rows:
        if progress.claim is None:
            choices = rows.filter(id__gt=progress.after) if progress.after else rows
            identity = choices.order_by("id").values_list("id", flat=True).first()
            if identity is None:
                break
            progress.claim = ClaimProgress(revision_id=identity)
        visible, expiry = verify_claim(context, progress.claim, budget)
        progress.recheck_after = earlier(progress.recheck_after, expiry)
        if visible is None:
            return None
        identity = progress.claim.revision_id
        if visible:
            meta = claim_metadata(context, identity)
            if meta is None:
                raise CatalogChanged("Library changed; refresh the read")
            progress.first_id = progress.first_id or identity
            progress.digest = digest([progress.digest, str(identity), meta.payload_hash])
        progress.after, progress.claim = str(identity), None
    else:
        return None
    if progress.first_id is None:
        raise KnowledgeNotFound("Page unavailable")
    state = PrivateState(
        operation="resolve",
        query_hash=digest(progress.selector.page_key),
        grants_hash=digest(sorted(context.access_grants)),
        fingerprint=fingerprint(context),
        physical_guard=library_physical_guard(context),
        recheck_after=progress.recheck_after,
    )
    token, _ = save_state(context, state)
    reference = wire.DerivedRevision(scope_token=token, as_of=state.observed_at)
    return VerifiedPage(
        selector=progress.selector,
        page_key=progress.selector.page_key,
        authority="derived_view",
        root_id=progress.first_id,
        selected_id=progress.first_id,
        current_id=progress.first_id,
        current_revision=reference,
        displayed_revision=reference,
        composition_hash=progress.digest,
        recheck_after=progress.recheck_after,
    )


def derived_window(
    context: KnowledgeRequestContext, progress: DeliveryProgress, budget: Budget
) -> WindowMaterial:
    members = []
    rows = derived_rows(context, progress.verified.page_key)
    vocabulary = load_organization_labels(context.organization_id)
    complete = False
    while budget.rows and budget.units:
        choices = rows.filter(_key__gt=progress.after) if progress.after else rows
        key = choices.order_by("_key").values_list("_key", flat=True).distinct().first()
        if key is None:
            complete = True
            break
        progress.verification = progress.verification or VerificationProgress(
            selector=Selector(page_key=key)
        )
        try:
            member: VerifiedPage | Literal[False] | None = verify_page(
                context, progress.verification, budget
            )
        except KnowledgeNotFound:
            member = False
        if member is None:
            break
        if member:
            members.append(verified_entry(context, member, vocabulary=vocabulary))
            budget.units -= 1
        progress.after, progress.verification = key, None
    return WindowMaterial(
        progress.verified.displayed_revision, wire.DerivedContent(members=members), [], complete
    )


def accessible_root(
    context: KnowledgeRequestContext, key: str, claim_id: uuid.UUID | None = None
) -> None:
    if key.startswith(("claim_type:", "object_type:")):
        exists = derived_rows(context, key).exists()
    elif key.startswith("entity:"):
        rows = identity_rows(context, indexed=True).filter(_key=key)
        if claim_id:
            meta = claim_metadata(context, claim_id, historical=True)
            rows = rows.filter(projection_id=meta.projection_id) if meta else rows.none()
        exists = rows.exists()
    elif key.startswith("brain:"):
        exists = scoped(BrainPage, context).filter(id=key[6:], status="accepted").exists()
    elif key.startswith("article:"):
        exists = article_rows(context).filter(knowledge_object__source_ref=key[8:]).exists()
    else:
        exists = document_root(context, Selector(page_key=key)) is not None
    if not exists:
        raise KnowledgeNotFound("Page unavailable")
