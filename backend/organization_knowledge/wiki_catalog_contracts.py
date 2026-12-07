"""Closed, versioned human-library read contracts; no publication authority."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal, Self
from uuid import UUID

from ._wiki_catalog_identity_refs import (
    catalog_version,
    identity_format,
    read_version,
    REFERENCE_RE,
)

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

if TYPE_CHECKING:
    from .wiki_catalog_graph import LibraryEdge

CollectionPurpose = Literal["catalog", "changes", "history", "resolve", "library_graph"]
Flag = Annotated[bool, Field(strict=True)]
Text = Annotated[str, Field(min_length=1)]
Token = Annotated[str, Field(min_length=1, max_length=512)]
SemanticIdentity = Annotated[str, Field(min_length=1)]


def _public_page_key(value: str) -> str:
    if value.lower().startswith("entity-ref:"):
        if not REFERENCE_RE.fullmatch(value):
            raise ValueError("invalid entity page address")
    elif value.lower().startswith("entity-anchor:") or (
        identity_format() == "reference.v1" and value.startswith("entity:")
    ):
        raise ValueError("semantic identity is not a public reference address")
    return value


PageKey = Annotated[str, Field(min_length=1, max_length=700), AfterValidator(_public_page_key)]
AuthorityKind = Literal[
    "accepted_claims", "authored_article", "native_brain", "governed_document", "derived_view"
]
BusinessType = Literal[
    "company",
    "account",
    "person",
    "segment",
    "concept",
    "fact",
    "play",
    "brief",
    "outcome",
    "source",
    "agent",
    "unclassified",
]


class NativeCompositionDigestV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    algorithm: Literal["native_composition.v1"] = "native_composition.v1"
    value: str = Field(pattern=r"^[0-9a-f]{64}$")


class NativeBrainProvenanceBindingV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    kind: Literal["native_brain"] = "native_brain"
    page_id: UUID
    revision: UUID
    version: int = Field(ge=1)
    composition_hash: NativeCompositionDigestV1


class NativeUnversionedProvenanceBindingV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    kind: Literal["native_unversioned"] = "native_unversioned"
    page_id: UUID
    revision: Literal["unversioned"] = "unversioned"
    composition_hash: NativeCompositionDigestV1


BrainProvenanceBindingV1 = Annotated[
    NativeBrainProvenanceBindingV1 | NativeUnversionedProvenanceBindingV1,
    Field(discriminator="kind"),
]


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    #: Optional fields a subclass leaves off the wire while they are ``None``, so a read
    #: that has no value for them stays byte-identical to the read before they existed.
    omit_when_none: ClassVar[tuple[str, ...]] = ()

    @model_serializer(mode="wrap")
    def omit_legacy_pending_version(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, object]:
        result = handler(self)
        if result.get("schema_version", "present") is None:
            result.pop("schema_version", None)
        for key in type(self).omit_when_none:
            if key in result and result[key] is None:
                result.pop(key)
        return result

    @model_validator(mode="after")
    def matching_versions(self) -> Self:
        schema = getattr(self, "schema_version", None)
        state = getattr(self, "read_state", None)
        if schema is not None and state is not None:
            expected = (
                "company_brain_read.v2"
                if schema == "company_brain_catalog.v2"
                else "company_brain_read.v1"
            )
            if state.version != expected:
                raise ValueError("catalog/read-state version mismatch")
        return self


class AcceptedSet(Closed):
    kind: Literal["accepted_set"] = "accepted_set"
    page_key: PageKey
    current_revision_ids: list[UUID]
    revision_set_hash: Text
    truncated: Flag


class AcceptedClaim(Closed):
    kind: Literal["accepted_claim"] = "accepted_claim"
    revision_id: UUID


class ArticleRevision(Closed):
    kind: Literal["article"] = "article"
    subject_key: PageKey
    revision_number: Annotated[int, Field(ge=1, strict=True)]


class NativeRevision(Closed):
    kind: Literal["native"] = "native"
    page_id: UUID
    revision_id: UUID
    version: Annotated[int, Field(ge=1, strict=True)]


class NativeUnversioned(Closed):
    kind: Literal["native_unversioned"] = "native_unversioned"
    page_id: UUID
    content_hash: Text
    reason: Literal["immutable_revision_not_recorded", "current_content_not_revision_bound"] = (
        "immutable_revision_not_recorded"
    )


class DocumentRevision(Closed):
    kind: Literal["document"] = "document"
    subject_key: PageKey
    document_kind: Literal["playbook", "motion_brief"]
    revision: Annotated[int, Field(ge=1, strict=True)]


class DerivedRevision(Closed):
    kind: Literal["derived"] = "derived"
    scope_token: Token
    as_of: datetime


RevisionRef = Annotated[
    AcceptedSet
    | AcceptedClaim
    | ArticleRevision
    | NativeRevision
    | NativeUnversioned
    | DocumentRevision
    | DerivedRevision,
    Field(discriminator="kind"),
]


def reference_key(reference: RevisionRef) -> str | None:
    if isinstance(reference, (ArticleRevision, DocumentRevision)):
        return reference.subject_key
    if isinstance(reference, AcceptedSet):
        return reference.page_key
    if isinstance(reference, (NativeRevision, NativeUnversioned)):
        return f"brain:{reference.page_id}"
    return None


#: The six groups a typed Brain page belongs to, in reading order. The group itself is
#: derived from ``business_pages.PAGE_CATALOG``; this is only the wire's closed set.
PageGroup = Literal["company", "market", "story", "motion", "memory", "support"]
#: How the Brain treats a new revision of a typed page.
PageBehaviour = Literal["evergreen", "learned", "log"]


class Filing(Closed):
    state: Literal["classified", "needs_home"]
    folder: Text | None
    basis: Literal["domain_identity", "native_folder", "native_type", "not_recorded"]


class CatalogRole(Closed):
    """One role an organization page holds toward the tenant (``competitor``, ``self`` ...)."""

    role: Text
    status: Literal["accepted", "proposed"]
    valid_from: str | None = None
    valid_to: str | None = None
    source_ref: str | None = None
    omit_when_none: ClassVar[tuple[str, ...]] = ("source_ref",)


class RoleProvenance(Closed):
    kind: Literal["accepted_member_brain_page_ref.v1"] = "accepted_member_brain_page_ref.v1"
    accepted_revision_id: UUID
    source_revision_id: UUID
    source_ref: Text
    native_page_id: UUID
    native_revision: NativeRevision | NativeUnversioned
    native_authority: Literal["native_brain"] = "native_brain"

    @model_validator(mode="after")
    def native_identity(self) -> Self:
        if self.native_revision.page_id != self.native_page_id:
            raise ValueError("role native identity mismatch")
        return self


class BrainType(Closed):
    """The Brain page type a native page declares, and where that type belongs.

    ``BusinessType`` is not extended: it names what a page *is to a surface* (an ICP is
    not an Account), and this block names the page's own Brain type and group, so a
    reader can show an ``icp`` page under Market without a twelfth content kind. Present
    only for a native page whose type is one of ``business_pages.PAGE_CATALOG``.
    """

    key: Text
    label: Text
    group: PageGroup
    behaviour: PageBehaviour


class Classification(Closed):
    type: BusinessType
    basis: Literal["domain_identity", "explicit_native_type", "authored_metadata", "not_recorded"]
    reference: RevisionRef | None
    filing: Filing
    #: Optional. Present only for a native Brain page that carries roles; ``BusinessType``
    #: is not extended, so a role is data on the entry and never a new kind on the wire.
    roles: list[CatalogRole] | None = None
    role_provenance: RoleProvenance | None = None
    #: Optional. The native page's own Brain page type, its label, its group and its
    #: behaviour; absent for every page whose type is not one of the 27 typed pages.
    brain_type: BrainType | None = None
    omit_when_none: ClassVar[tuple[str, ...]] = ("roles", "role_provenance", "brain_type")


class Eligibility(Closed):
    library_readable: Literal[True] = True
    canonical_claim_context: Flag
    authored_context: Literal["eligible", "agent_approval_required", "not_applicable"]
    authority_label: Text


class CatalogEntry(Closed):
    page_key: PageKey
    subject_slug: Text | None
    title: Text
    authority_kind: AuthorityKind
    classification: Classification
    eligibility: Eligibility
    revision: RevisionRef
    updated_at: datetime | None
    as_of: datetime | None
    matched_fields: list[Literal["title", "body"]]
    excerpt: str | None

    @model_validator(mode="after")
    def identity_matches(self) -> Self:
        expected = {
            "accepted_claims": {"accepted_set", "accepted_claim"},
            "authored_article": {"article"},
            "native_brain": {"native", "native_unversioned"},
            "governed_document": {"document"},
            "derived_view": {"derived"},
        }
        if self.revision.kind not in expected[self.authority_kind]:
            raise ValueError("authority/revision mismatch")
        if (
            isinstance(self.revision, (ArticleRevision, DocumentRevision))
            and self.revision.subject_key != self.page_key
        ):
            raise ValueError("subject mismatch")
        if (
            isinstance(self.revision, (NativeRevision, NativeUnversioned))
            and self.page_key != f"brain:{self.revision.page_id}"
        ):
            raise ValueError("native identity mismatch")
        if isinstance(self.revision, AcceptedSet) and self.revision.page_key != self.page_key:
            raise ValueError("accepted identity mismatch")
        if self.eligibility.canonical_claim_context != (self.authority_kind == "accepted_claims"):
            raise ValueError("canonical authority mismatch")
        # A page type is the native page's own declaration. No other authority has one,
        # so the boundary refuses it rather than letting a caller make one up.
        if (
            self.classification.brain_type is not None
            and self.authority_kind != "native_brain"
        ):
            raise ValueError("a page type belongs to a native Brain page")
        return self


class PageReadBinding(Closed):
    page_key: PageKey
    displayed_revision: RevisionRef
    current_revision: RevisionRef
    content_window_index: Annotated[int, Field(ge=0, strict=True)]
    body_hash: Text
    link_basis_hash: Text
    temporal_basis: Literal["current_library", "historical_body_current_visibility"]

    @model_validator(mode="after")
    def revision_identity(self) -> Self:
        for reference in (self.displayed_revision, self.current_revision):
            key = reference_key(reference)
            if key is not None and key != self.page_key:
                raise ValueError("page binding identity mismatch")
        if (
            self.temporal_basis == "current_library"
            and self.displayed_revision != self.current_revision
        ):
            raise ValueError("current page binding has historical revision")
        return self


class ReadStateCommon(Closed):
    version: Literal["company_brain_read.v1", "company_brain_read.v2"] = Field(
        default_factory=read_version
    )
    scope_token: Token
    library_fingerprint: Text
    observed_at: datetime


class CollectionReadState(ReadStateCommon):
    kind: Literal["collection"] = "collection"
    purpose: CollectionPurpose
    query_hash: Text


class PageReadState(ReadStateCommon, PageReadBinding):
    kind: Literal["page"] = "page"


class BatchLinkReadState(ReadStateCommon):
    kind: Literal["batch_links"] = "batch_links"
    query_hash: Text
    sources: Annotated[list[PageReadBinding], Field(min_length=1, max_length=50)]

    @model_validator(mode="after")
    def unique_sources(self) -> Self:
        identities = [
            (row.page_key, row.displayed_revision.model_dump_json(), row.content_window_index)
            for row in self.sources
        ]
        if len(set(identities)) != len(identities):
            raise ValueError("duplicate source binding")
        return self


class BatchLinkRequest(Closed):
    sources: Annotated[list[PageReadState], Field(min_length=1, max_length=50)]
    direction: Literal["outgoing", "incoming", "graph"]
    depth: Annotated[int, Field(ge=1, le=2, strict=True)]
    limit: Annotated[int, Field(ge=1, le=100, strict=True)]
    cursor: Token | None

    @model_validator(mode="after")
    def unique_sources(self) -> Self:
        keys = [
            (row.page_key, row.displayed_revision.model_dump_json(), row.content_window_index)
            for row in self.sources
        ]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate source binding")
        return self


ReadState = Annotated[
    CollectionReadState | PageReadState | BatchLinkReadState, Field(discriminator="kind")
]


class CatalogPagination(Closed):
    limit: Annotated[int, Field(ge=1, le=100, strict=True)]
    next_cursor: Token | None
    complete: Flag

    @model_validator(mode="after")
    def continuation(self) -> Self:
        if self.complete != (self.next_cursor is None):
            raise ValueError("completeness/continuation mismatch")
        return self


class CatalogReceipt(Closed):
    receipt_id: UUID
    request_id: Text


class FacetRow(Closed):
    key: Text
    label: Text
    count: Annotated[int, Field(ge=0, strict=True)] | None
    count_basis: Literal["exact", "lower_bound", "not_measured"]

    @model_validator(mode="after")
    def measured(self) -> Self:
        if (self.count is None) != (self.count_basis == "not_measured"):
            raise ValueError("count basis mismatch")
        return self


class CatalogFacets(Closed):
    scope: Literal["filtered_library"] = "filtered_library"
    basis_hash: Text
    classifications: list[FacetRow]
    authorities: list[FacetRow]
    filing: list[FacetRow]
    complete: Flag
    next_cursor: Token | None

    @model_validator(mode="after")
    def continuation(self) -> Self:
        if self.complete != (self.next_cursor is None):
            raise ValueError("facet completeness mismatch")
        for row in self.classifications + self.authorities + self.filing:
            if (row.count_basis == "exact") != self.complete:
                raise ValueError("facet count basis mismatch")
        return self


class CatalogCounts(Closed):
    library_pages: Annotated[int, Field(ge=0, strict=True)] | None
    counts_complete: Flag
    by_authority: list[FacetRow]

    @model_validator(mode="after")
    def completeness(self) -> Self:
        if self.counts_complete != (self.library_pages is not None):
            raise ValueError("count completeness mismatch")
        return self


ClosingCheck = Literal["verified", "skipped_over_bound", "skipped_nothing_scanned"]
EntriesStop = Literal[
    "library_exhausted",
    "limit_reached",
    "deadline_expired",
    "budget_spent",
    "page_deferred",
    "governed_document_held",
    "facets_continuation",
    "recent_window_exhausted",
]

ChangesStop = Literal[
    "authorized_library_empty",
    "ledger_exhausted",
    "no_authorized_events",
    "window_exhausted",
    "limit_reached",
    "continuation",
]


class ChangesScan(Closed):
    """What one recent-changes answer checked, reported on the page itself.

    ``scanned_events`` counts ledger events this answer examined and
    ``authorized_events`` counts those whose exact page passed current
    visibility. Raw candidate rows rejected before they became events are not
    counted. A completed page with no entries names why: it proves the
    authorized library empty, reaches the end of the event ledger, stops at the
    work bound with no authorized event found when no event is in flight, or
    could not finish one work unit inside its unit bound (``window_exhausted``).

    ``advanced`` states whether this answer moved the continuation position. It
    exists because the cursor token cannot: the token is minted fresh for every
    answer, so an answer that recorded nothing still returns a new one, and a
    reader watching tokens cannot tell it from real progress. A non-complete page
    always advances (enforced on ``RecentChangePage``), so ``advanced`` is the
    machine-checkable form of "this cursor leads somewhere". ``scanned_events``
    on a ``no_authorized_events`` page discloses a count of examined-but-unshown
    events, never their content or identity.
    """

    scanned_events: Annotated[int, Field(ge=0, strict=True)]
    authorized_events: Annotated[int, Field(ge=0, strict=True)]
    ledger_exhausted: Flag
    advanced: Flag
    stop: ChangesStop


class RecentWindow(Closed):
    """The accepted-claim identity scan read only the newest revisions.

    Present on a page only when the organization holds more accepted revisions
    than the window, so older accepted-claim pages were not loaded. Entry and
    facet counts describe the loaded pages; ``counts_complete`` is false and
    ``library_pages`` is null, so the window is never read as the whole library.
    """

    revisions_considered: Annotated[int, Field(ge=1, strict=True)]
    older_revisions_not_loaded: Flag


class CatalogAnswerBound(Closed):
    """How one catalog answer spent its time bound, reported on the page itself.

    ``overhead_seconds`` is the whole-library opening work (physical guard and
    fingerprint) that no bound can shrink. ``closing_check`` names whether the
    closing proof ran or was skipped, and ``entries_stop`` names why the entry
    scan ended, so a short or empty answer is labelled rather than silent.
    """

    bound_seconds: Annotated[float, Field(gt=0)]
    elapsed_seconds: Annotated[float, Field(ge=0)]
    overhead_seconds: Annotated[float, Field(ge=0)]
    closing_check: ClosingCheck
    entries_stop: EntriesStop
    recent_window: RecentWindow | None = None

    @model_serializer(mode="wrap")
    def omit_absent_window(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        """Readers validate this block strictly, so an absent window is omitted, not null."""
        data = handler(self)
        if data.get("recent_window") is None:
            data.pop("recent_window", None)
        return data


class CatalogPage(Closed):
    schema_version: Literal["company_brain_catalog.v1", "company_brain_catalog.v2"] = Field(
        default_factory=catalog_version
    )
    entries: list[CatalogEntry]
    counts: CatalogCounts
    pagination: CatalogPagination
    read_state: CollectionReadState
    receipt: CatalogReceipt
    facets: CatalogFacets
    # catalog() always sets this. It is absent only on pages assembled outside the
    # reader, such as replay fixtures, which predate the bound report.
    answer_bound: CatalogAnswerBound | None = None

    @model_validator(mode="after")
    def purpose(self) -> Self:
        if self.read_state.purpose != "catalog":
            raise ValueError("catalog binding required")
        return self


class Citation(Closed):
    revision_id: UUID
    source_ref: Text
    observed_at: datetime


class TextSpan(Closed):
    start: Annotated[int, Field(ge=0, strict=True)]
    end: Annotated[int, Field(ge=0, strict=True)]
    complete: Flag

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.end < self.start:
            raise ValueError("reversed text span")
        return self

    def check_text(self, text: str) -> None:
        if self.end != self.start + len(text):
            raise ValueError("text span mismatch")


class TextFragment(Closed):
    text: str
    text_span: TextSpan

    @model_validator(mode="after")
    def span_matches(self) -> Self:
        self.text_span.check_text(self.text)
        return self


class ContentWindow(Closed):
    index: Annotated[int, Field(ge=0, strict=True)]
    complete: Flag
    next_cursor: Token | None

    @model_validator(mode="after")
    def continuation(self) -> Self:
        if self.complete != (self.next_cursor is None):
            raise ValueError("content continuation mismatch")
        return self


class Statement(TextFragment):
    revision: AcceptedClaim
    text: str
    citation: Citation

    @model_validator(mode="after")
    def citation_matches(self) -> Self:
        if self.revision.revision_id != self.citation.revision_id:
            raise ValueError("statement citation mismatch")
        return self


class AcceptedContent(Closed):
    kind: Literal["accepted_claims"] = "accepted_claims"
    statements: list[Statement]


class _MarkdownContent(Closed):
    markdown: str
    markdown_span: TextSpan

    @model_validator(mode="after")
    def span_matches(self) -> Self:
        self.markdown_span.check_text(self.markdown)
        return self


class ArticleContent(_MarkdownContent):
    kind: Literal["authored_article"] = "authored_article"


class NativeClaim(TextFragment):
    id: UUID
    text: str
    source_ref: Text
    observed_at: datetime


class RecordedReasonPreview(Closed):
    text: Annotated[str, Field(min_length=1, max_length=2000)]
    complete: Flag


RecordedReasonFragment = TextFragment


class NativeContent(_MarkdownContent):
    kind: Literal["native_brain"] = "native_brain"
    markdown: str
    claims: list[NativeClaim]
    revision_reason: RecordedReasonFragment | None

    @model_validator(mode="after")
    def body_precedes_claims(self) -> Self:
        if self.claims and not self.markdown_span.complete:
            raise ValueError("native body must precede claims")
        return self


class DocumentSlot(Closed):
    key: Text
    text: str | None
    text_span: TextSpan | None
    citations: list[Citation]

    @model_validator(mode="after")
    def span_matches(self) -> Self:
        if (self.text is None) != (self.text_span is None):
            raise ValueError("null text span mismatch")
        if self.text_span is not None and self.text is not None:
            self.text_span.check_text(self.text)
        return self


DocumentField = Literal[
    "identity",
    "motion_type",
    "status",
    "slot_description",
    "slot_default",
    "slot_type",
    "slot_required",
    "source_binding",
    "chain_stage",
    "exemplar",
    "used_by",
    "freshness",
    "creator",
    "pinned_playbook",
    "resolved_binding",
    "adjustment",
    "approval",
]


class DocumentComponent(TextFragment):
    field: DocumentField
    key: Text
    representation: Literal["text", "json"]
    availability: Literal["available", "unavailable"]
    citations: list[Citation]

    @model_validator(mode="after")
    def unavailable_is_empty(self) -> Self:
        if self.availability == "unavailable" and (self.text or self.citations):
            raise ValueError("unavailable document content")
        return self


class DocumentContent(Closed):
    kind: Literal["governed_document"] = "governed_document"
    document_kind: Literal["playbook", "motion_brief"]
    slots: list[DocumentSlot]
    components: list[DocumentComponent]


class DerivedContent(Closed):
    kind: Literal["derived_view"] = "derived_view"
    members: list[CatalogEntry]


Content = Annotated[
    AcceptedContent | ArticleContent | NativeContent | DocumentContent | DerivedContent,
    Field(discriminator="kind"),
]


OwnerActionKind = Literal[
    "article_edit", "article_restore", "canonical_correction", "native_restore", "document_open"
]
HistoryScope = Literal[
    "whole_native_page", "article", "claim_projection", "document", "unavailable"
]
LinkDirection = Literal["outgoing", "incoming", "graph"]
NativeEventKind = Literal["native_accepted", "native_edited", "native_revision_recorded"]


class OwnerAction(Closed):
    action: OwnerActionKind
    owner: Literal["wiki_articles", "accepted_knowledge", "brain", "playbook"]
    target: RevisionRef
    base: RevisionRef
    owner_receipt: Token | None
    availability: Literal["available", "disabled"]
    reason: (
        Literal["read_only", "unsupported_owner", "permission_required", "history_unavailable"]
        | None
    )
    concurrency: Literal[
        "server_expected_revision", "owner_request_only", "owner_latest_at_execution", "read_only"
    ]

    @model_validator(mode="after")
    def owner_boundary(self) -> Self:
        allowed = {
            "article_edit": ("wiki_articles", "server_expected_revision", {"article"}),
            "article_restore": ("wiki_articles", "server_expected_revision", {"article"}),
            "canonical_correction": (
                "accepted_knowledge",
                "owner_request_only",
                {"accepted_claim"},
            ),
            "native_restore": ("brain", "owner_latest_at_execution", {"native"}),
            "document_open": ("playbook", "read_only", {"document"}),
        }
        owner, concurrency, kinds = allowed[self.action]
        if self.owner != owner or self.concurrency != concurrency or self.target.kind not in kinds:
            raise ValueError("owner action mismatch")
        if (self.availability == "available") != (self.reason is None):
            raise ValueError("action availability mismatch")
        if (
            self.action.startswith("article_")
            and self.availability == "available"
            and not self.owner_receipt
        ):
            raise ValueError("article owner receipt required")
        if self.action == "document_open" and self.availability != "disabled":
            raise ValueError("document owner transport unavailable")
        if (
            reference_key(self.base) is not None
            and reference_key(self.target) is not None
            and reference_key(self.base) != reference_key(self.target)
        ):
            raise ValueError("owner base identity mismatch")
        return self


class Link(Closed):
    origin: Literal["accepted_relationship", "article_mention", "native_mention"]
    source_page_key: PageKey
    source_revision: RevisionRef
    source_content_window_index: Annotated[int, Field(ge=0, strict=True)]
    target_page_key: PageKey | None
    target_revision: RevisionRef | None
    relationship_type: Text | None
    resolution: Literal["resolved", "unresolved_or_unavailable", "ambiguous"]
    anchor_text: str
    context_excerpt: str | None
    evidence_revision_id: UUID | None

    @model_validator(mode="after")
    def endpoints(self) -> Self:
        link_endpoints(self)
        return self


def link_endpoints(link: Link | LibraryEdge) -> None:
    """Endpoint rules shared by window-bound links and library-graph edges."""
    resolved = link.resolution == "resolved"
    if resolved != (link.target_page_key is not None and link.target_revision is not None):
        raise ValueError("target resolution mismatch")
    if not resolved and (link.target_page_key is not None or link.target_revision is not None):
        raise ValueError("unresolved target must be opaque")
    if reference_key(link.source_revision) not in (None, link.source_page_key):
        raise ValueError("link source identity mismatch")
    if link.target_revision is not None and reference_key(link.target_revision) not in (
        None,
        link.target_page_key,
    ):
        raise ValueError("link target identity mismatch")
    factual = link.origin == "accepted_relationship"
    if factual != (link.evidence_revision_id is not None and link.relationship_type is not None):
        raise ValueError("relationship evidence mismatch")


class LinkPage(Closed):
    links: list[Link]
    read_state: Annotated[PageReadState | BatchLinkReadState, Field(discriminator="kind")]
    pagination: CatalogPagination
    truncated: Flag
    visible_count: Annotated[int, Field(ge=0, strict=True)]
    direction: LinkDirection
    history_availability: Literal["available", "historical_graph_not_recorded"]

    @model_validator(mode="after")
    def sources_bound(self) -> Self:
        if self.visible_count != len(self.links) or len(self.links) > self.pagination.limit:
            raise ValueError("link count mismatch")
        if not self.truncated and not self.pagination.complete:
            raise ValueError("link completeness mismatch")
        sources = (
            self.read_state.sources
            if isinstance(self.read_state, BatchLinkReadState)
            else [self.read_state]
        )
        if self.direction == "outgoing":
            for link in self.links:
                if not any(
                    link.source_page_key == row.page_key
                    and link.source_revision == row.displayed_revision
                    and link.source_content_window_index == row.content_window_index
                    for row in sources
                ):
                    raise ValueError("unbound link source")
        if self.history_availability != "available" and self.links:
            raise ValueError("historical graph is unavailable")
        return self


class ReaderPage(Closed):
    status: Literal["readable"] = "readable"
    content_window: ContentWindow
    entry: CatalogEntry
    content: Content
    properties: list[DocumentSlot]
    links: LinkPage
    actions: list[OwnerAction]
    alias_from: str | None
    mode: Literal["current", "historical"]
    displayed_revision: RevisionRef
    current_revision: RevisionRef
    previous_revision: RevisionRef | None
    history_scope: HistoryScope
    read_state: PageReadState

    @model_validator(mode="after")
    def joint_binding(self) -> Self:
        if self.content_window.index != self.read_state.content_window_index:
            raise ValueError("content window index mismatch")
        if self.entry.revision != self.displayed_revision:
            raise ValueError("entry/displayed revision mismatch")
        if (
            self.content.kind != self.entry.authority_kind
            or self.read_state != self.links.read_state
        ):
            raise ValueError("body/link authority mismatch")
        if (
            self.entry.page_key != self.read_state.page_key
            or self.displayed_revision != self.read_state.displayed_revision
            or self.current_revision != self.read_state.current_revision
        ):
            raise ValueError("body revision binding mismatch")
        if (self.mode == "current") != (self.read_state.temporal_basis == "current_library"):
            raise ValueError("temporal binding mismatch")
        for action in self.actions:
            target = (
                self.current_revision
                if action.action == "article_edit"
                else self.displayed_revision
            )
            if action.base != self.current_revision or action.target != target:
                raise ValueError("owner action is not bound to this read")
        return self


class ReaderPending(Closed):
    schema_version: Literal["company_brain_catalog.v2"] | None = Field(
        default_factory=lambda: (
            "company_brain_catalog.v2" if catalog_version() == "company_brain_catalog.v2" else None
        )
    )
    status: Literal["incomplete"] = "incomplete"
    phase: Literal["verification"] = "verification"
    next_cursor: Token
    scope_token: Token


ReaderResult = Annotated[ReaderPage | ReaderPending, Field(discriminator="status")]


class RevisionSummary(Closed):
    revision: RevisionRef
    previous_revision: RevisionRef | None
    created_at: datetime
    actor: str | None
    reason_preview: RecordedReasonPreview | None
    is_current: Flag


class HistoryPage(Closed):
    scope: HistoryScope
    entries: list[RevisionSummary]
    pagination: CatalogPagination
    read_state: CollectionReadState

    @model_validator(mode="after")
    def purpose(self) -> Self:
        if self.read_state.purpose != "history":
            raise ValueError("history binding required")
        return self


class RecentChange(Closed):
    page_key: PageKey
    page_title: Annotated[str, Field(min_length=1, max_length=255)] | None
    authority_kind: AuthorityKind
    revision: RevisionRef
    previous_revision: RevisionRef | None
    change: Literal[
        "accepted_revision",
        "article_saved",
        "native_accepted",
        "native_edited",
        "native_revision_recorded",
        "document_revised",
    ]
    changed_at: datetime
    actor: str | None
    reason_preview: RecordedReasonPreview | None


class RecentChangePage(Closed):
    schema_version: Literal["company_brain_catalog.v1", "company_brain_catalog.v2"] = Field(
        default_factory=catalog_version
    )
    entries: list[RecentChange]
    pagination: CatalogPagination
    scan: ChangesScan
    read_state: CollectionReadState
    receipt: CatalogReceipt

    @model_validator(mode="after")
    def purpose(self) -> Self:
        if self.read_state.purpose != "changes":
            raise ValueError("changes binding required")
        return self

    @model_validator(mode="after")
    def stop_agrees_with_completeness(self) -> Self:
        terminal = self.scan.stop in (
            "authorized_library_empty",
            "ledger_exhausted",
            "no_authorized_events",
            "window_exhausted",
        )
        if self.pagination.complete != terminal:
            raise ValueError("changes completeness/stop mismatch")
        if (self.scan.stop == "ledger_exhausted") != self.scan.ledger_exhausted:
            raise ValueError("ledger_exhausted stop and flag disagree")
        # A cursor is only worth issuing when the next request starts where this
        # one did not. Without this an empty answer could hand back a cursor that
        # re-runs the same work, and the reader would offer "more remain" forever.
        if not self.pagination.complete and not self.scan.advanced:
            raise ValueError("a changes continuation must advance the cursor")
        return self


class Resolved(Closed):
    status: Literal["resolved"] = "resolved"
    page_key: PageKey
    alias_from: str | None
    focus_claim: AcceptedClaim | None
    requested_revision: RevisionRef | None
    current_revision: RevisionRef
    read_state: CollectionReadState

    @model_validator(mode="after")
    def purpose(self) -> Self:
        if self.read_state.purpose != "resolve":
            raise ValueError("resolve binding required")
        return self


class Incomplete(Closed):
    schema_version: Literal["company_brain_catalog.v2"] | None = Field(
        default_factory=lambda: (
            "company_brain_catalog.v2" if catalog_version() == "company_brain_catalog.v2" else None
        )
    )
    status: Literal["incomplete"] = "incomplete"
    next_cursor: Token
    scope_token: Token


Resolution = Annotated[Resolved | Incomplete, Field(discriminator="status")]


class CatalogQuery(Closed):
    q: Annotated[str, Field(max_length=200)] = ""
    classification: BusinessType | None = None
    authority: AuthorityKind | None = None
    filing: Literal["needs_home", "filed", "native_folder"] | None = None
    folder: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    limit: Annotated[int, Field(ge=1, le=100, strict=True)] = 50

    @model_validator(mode="after")
    def folder_filter(self) -> Self:
        if (self.filing == "native_folder") != (self.folder is not None):
            raise ValueError("folder requires native_folder")
        return self


class _CatalogEvent(Closed):
    canonical_address: PageKey | None = None
    id: UUID
    created_at: datetime
    rank: int
    page_key: str
    revision: RevisionRef
    actor: str | None = None
    is_current: bool = False
    native_change: NativeEventKind = "native_revision_recorded"


def text_span(offset: int, fragment: str, total: int) -> TextSpan:
    return TextSpan(
        start=offset, end=offset + len(fragment), complete=offset + len(fragment) == total
    )
