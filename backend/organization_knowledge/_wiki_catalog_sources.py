"""Scoped projected queries and private, short-lived catalog continuation state."""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Literal, TypeVar

from django.contrib.postgres.aggregates import JSONBAgg
from django.core import signing
from django.core.cache import cache
from django.db import connections, transaction
from django.db.utils import OperationalError, ProgrammingError
from django.db.models import (
    BooleanField,
    Case,
    CharField,
    DateTimeField,
    Exists,
    F,
    Func,
    IntegerField,
    Model,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.expressions import Col
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast, JSONObject, Least, Length, Substr
from django.db.models.lookups import Exact, GreaterThan, LessThanOrEqual
from django.utils import timezone

from pydantic import Field
from rest_framework.renderers import JSONRenderer

from command_center.tenant_binding import bound_organization_leg
from tenancy.connection_manager import alias_connection_fingerprint, current_tenant_db_alias

from . import wiki_catalog_contracts as wire
from ._wiki_catalog_identity_refs import (
    IdentityFormat,
    chain_deadline,
    checkpoint_state,
    identity_format,
    retain_deadline,
)
from ._wiki_catalog_queries import claim_lineage, point_value, scoped
from .graph_snapshot import _eligible_projections
from .library_version import (
    LIBRARY_GUARD_TABLES,
    TIME_BEARING_TABLES,
    TRIGGER_NAME,
    VERSION_TABLE,
)
from .identity_key import IDENTITY_WHITESPACE, annotate_identity, ensure_identity_keys  # noqa: F401
from .models import (
    AcceptedKnowledgeIdentityKey,
    AcceptedKnowledgeInvalidation,
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRelationship,
    AcceptedKnowledgeRetraction,
    AcceptedKnowledgeRevision,
    BrainClaim,
    BrainPage,
    BrainPageRevision,
    Brief,
    KnowledgeAccessPolicy,
    KnowledgeAccessReceipt,
    KnowledgeCandidate,
    KnowledgeCandidateInput,
    KnowledgeEvidence,
    KnowledgeObject,
    KnowledgeRevision,
    KnowledgeTombstone,
    Playbook,
    PlaybookSlot,
    PlaybookSourceBinding,
)
from .services import (
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _create_receipt,
    _validate_context,
)
from .wiki_articles import ARTICLE_OBJECT_TYPE, ARTICLE_PROVIDER_KEY

BATCH = 200
SCAN_BUDGET = 1000
# A page's authority costs several queries, so a request may verify only a
# bounded number of pages. The remainder continues on the cursor, exactly as
# the row budget already does; this keeps one reader request from verifying the
# whole library before it can answer.
SCAN_PAGE_BUDGET = 80
# One request must answer well inside the reader's collection deadline (15 s).
# A single expensive page can outlast the page budget, so the scan is bounded
# by wall clock as well and continues on the cursor when either bound fires.
# The endpoint always answers with the pages verified so far, and a complete
# read is assembled across continuations.
CATALOG_REQUEST_SECONDS = 4.0
# The accepted-claim identity scan reads only this many of an organization's newest
# accepted revisions. ``SELECT DISTINCT <identity key> ORDER BY <identity key>`` has
# to compute the key (two projection subqueries per row) for every eligible
# revision before it can answer, and that key cannot be indexed: Postgres refuses a
# subquery in an index expression. Measured on 120k revisions: 7.5 to 16 s per
# statement, one such statement per entry. The window makes it O(window). Pages
# older than the window are reported as not loaded (``wire.RecentWindow``), never
# presented as absent, and reads that name one revision are not windowed.
CATALOG_RECENT_REVISIONS: int | None = None
TEXT_BLOCK = 16384
TEXT_BYTES = 131072
TOKEN_TTL = 900
TOKEN_SALT = "company-brain-catalog.v1"
M = TypeVar("M", bound=Model)


logger = logging.getLogger(__name__)


class CatalogChanged(KnowledgeServiceError):
    pass


@dataclass
class Budget:
    rows: int = SCAN_BUDGET
    text_bytes: int = TEXT_BYTES
    units: int = 100
    response_bytes: int = 1024 * 1024 - 8192
    pages: int = SCAN_PAGE_BUDGET
    deadline: float | None = None
    candidate_batches: int | None = None

    def take(self, rows: int = 1) -> bool:
        if rows < 0:
            raise ValueError("Negative work")
        if self.rows < rows:
            return False
        self.rows -= rows
        return True

    def take_page(self) -> bool:
        if self.pages <= 0:
            return False
        self.pages -= 1
        return True

    def admit(self, value: wire.Closed) -> bool:
        # Charge the rendered representation, including repeated identity fields,
        # escaping and one array separator, before advancing delivered state.
        size = len(JSONRenderer().render(value.model_dump(mode="json"))) + 1
        if size > self.response_bytes:
            return False
        self.response_bytes -= size
        return True

    def expired(self) -> bool:
        """Wall-clock exhaustion, checked per scanned page so a request returns."""
        return self.deadline is not None and time.monotonic() >= self.deadline


class PhysicalReadGuard(wire.Closed):
    alias: str
    configuration_hash: str
    incarnation_hash: str


class Selector(wire.Closed):
    page_key: wire.SemanticIdentity
    revision: wire.RevisionRef | None = None


class ClaimProgress(wire.Closed):
    revision_id: uuid.UUID
    historical: bool = False
    input_position: int = 0
    evidence_after: uuid.UUID | None = None
    input_evidence_after: uuid.UUID | None = None


class RoleBinding(wire.Closed):
    accepted_revision_id: uuid.UUID
    source_revision_id: uuid.UUID
    source_ref: str
    slug: str


class VerificationProgress(wire.Closed):
    phase: Literal["verification"] = "verification"
    selector: Selector
    alias_from: str | None = None
    stage: Literal[
        "members",
        "claims",
        "histories",
        "native_hash",
        "native_compare",
        "selected",
    ] = "members"
    after: str = ""
    active_id: uuid.UUID | None = None
    ordinal: int = 0
    offset: int = 0
    field: int = 0
    count: int = 0
    first_id: uuid.UUID | None = None
    source_id: uuid.UUID | None = None
    digest: str = ""
    comparison_equal: bool = True
    body_compared: bool = False
    claim: ClaimProgress | None = None
    nested_after: str = ""
    recheck_after: datetime | None = None
    latest_id: uuid.UUID | None = None
    current_digest: str = ""
    member_scan_after: str = ""
    role_resolution: RoleResolution | None = None


class RoleTextProgress(wire.Closed):
    offset: int = Field(default=0, ge=0)
    processed_bytes: int = Field(default=0, ge=0)


class RoleResolution(wire.Closed):
    evaluated_at: datetime = Field(default_factory=timezone.now)
    binding: RoleBinding | None = None
    invalid: bool = False
    native: VerificationProgress | None = None
    role_after: int = 0
    role_text: RoleTextProgress = Field(default_factory=RoleTextProgress)
    roles: list[wire.CatalogRole] = Field(default_factory=list)
    provenance: wire.RoleProvenance | None = None
    complete: bool = False


class VerifiedPage(wire.Closed):
    selector: Selector
    page_key: wire.SemanticIdentity
    authority: wire.AuthorityKind
    root_id: uuid.UUID
    selected_id: uuid.UUID
    current_id: uuid.UUID
    current_revision: wire.RevisionRef
    displayed_revision: wire.RevisionRef
    roles: list[wire.CatalogRole] | None = None
    role_provenance: wire.RoleProvenance | None = None
    member_count: int = 0
    composition_hash: str
    recheck_after: datetime | None = None
    alias_from: str | None = None


class DeliveryProgress(wire.Closed):
    phase: Literal["delivery"] = "delivery"
    verified: VerifiedPage
    verification: VerificationProgress | None = None
    window_index: int = 0
    stage: int = 0
    after: str = ""
    ordinal: int = 0
    offset: int = 0
    body_length: int = 0


ReaderProgress = Annotated[VerificationProgress | DeliveryProgress, Field(discriminator="phase")]


class Progress(wire.Closed):
    #: The population this position is inside (see ``wiki_catalog.POPULATIONS``), or
    #: ``POPULATIONS_DONE`` when none remains.
    phase: int = 0
    #: The populations this continuation visits, in the order it visits them. It is part
    #: of the position, not of the query: a query decides its order, and a token written
    #: under another order -- including one from before the order existed, whose numeric
    #: phase named a different population -- is refused rather than resumed into a walk
    #: that would skip populations and then call itself complete.
    order: tuple[int, ...] = ()
    after: str = ""
    key: str = ""
    reader: ReaderProgress | None = None
    visible_hash: str = ""
    counts: dict[str, int] = Field(default_factory=dict)
    classes: dict[str, int] = Field(default_factory=dict)
    filing: dict[str, int] = Field(default_factory=dict)
    matched: bool = False
    match_field: str = ""
    match_id: str = ""
    recheck_after: datetime | None = None


class SourceSlice(wire.Closed):
    kind: Literal["article", "native", "claim", "frozen"]
    identity: uuid.UUID
    ordinal: int = 0
    start: int
    end: int


class PrivateState(wire.Closed):
    identity_format: IdentityFormat = Field(default_factory=identity_format)
    chain_deadline: datetime = Field(default_factory=chain_deadline)
    observed_at: datetime = Field(default_factory=timezone.now)
    operation: wire.CollectionPurpose | Literal["facets", "page", "links"]
    query_hash: str
    grants_hash: str
    fingerprint: str
    physical_guard: PhysicalReadGuard | None = None
    recheck_after: datetime | None = None
    progress: Progress | None = None
    facet_progress: Progress | None = None
    reader: ReaderProgress | None = None
    binding: wire.PageReadBinding | None = None
    previous_token: str | None = None
    link_fields: list[SourceSlice] = Field(default_factory=list, max_length=100)


class ClaimMeta(wire.Closed):
    id: uuid.UUID
    projection_id: uuid.UUID
    candidate_id: uuid.UUID
    source_revision_id: uuid.UUID
    source_ref: str
    payload_hash: str
    candidate_hash: str
    compiler: str
    claim_type: str
    created_at: datetime
    as_of: datetime
    current_deadline: datetime | None
    retention_until: datetime | None
    supersedes_revision_id: uuid.UUID | None
    key: str
    kind: str
    subject: str
    reflection_count: int | None
    reflection_kind: str | None
    brain_page_kind: str | None = None
    brain_page_length: int | None = None
    brain_page_ref: str | None = None


class Scalar(wire.Closed):
    fragment: str
    total: int


if TYPE_CHECKING:
    from ._wiki_catalog_documents import Root
    from ._wiki_catalog_windows import NativeInputs


@dataclass(frozen=True)
class CompletedClaim:
    metadata: ClaimMeta
    evidence: tuple[uuid.UUID, ...] | None
    expiry: datetime | None


@dataclass(frozen=True)
class PredicateRead:
    """A full predicate observation, including absence; never a verified claim."""

    metadata: ClaimMeta | None


@dataclass(frozen=True)
class PageMemberRead:
    """Complete current member enumeration, independent of member verification."""

    binding: str
    members: tuple[ClaimMeta, ...]


@dataclass
class PendingPageProof:
    progress: VerificationProgress
    members: dict[uuid.UUID, ClaimMeta] = field(default_factory=dict)
    read_members: PageMemberRead | None = None
    root: Root | None = None
    rows: int = 0
    text_bytes: int = 0
    units: int = 0


@dataclass(frozen=True)
class CompletedNativeProof:
    page: VerifiedPage
    root: Root
    rows: int
    text_bytes: int
    units: int


@dataclass
class OperationProofs:
    """Completed material for one context and opening fingerprint; never a token."""

    context: KnowledgeRequestContext
    binding: str
    fingerprint: str
    claims: dict[tuple[uuid.UUID, bool], CompletedClaim] = field(default_factory=dict)
    evidence: dict[uuid.UUID, tuple[uuid.UUID, ...]] = field(default_factory=dict)
    pending: dict[int, PendingPageProof] = field(default_factory=dict)
    members: dict[str, tuple[ClaimMeta, ...]] = field(default_factory=dict)
    native: dict[str, CompletedNativeProof] = field(default_factory=dict)
    native_inputs: dict[str, NativeInputs] = field(default_factory=dict)
    native_input_acquisitions: int = 0
    native_input_hits: int = 0
    governed_input_hits: int = 0
    predicate_reads: dict[str, PredicateRead] = field(default_factory=dict)
    page_reads: dict[str, PageMemberRead] = field(default_factory=dict)
    predicate_executions: dict[tuple[uuid.UUID, bool], int] = field(default_factory=dict)
    material_hits: int = 0
    member_material_hits: int = 0
    hits: int = 0
    misses: int = 0
    incomplete: int = 0

    def key(self, predicate: str, value: object) -> str:
        return digest([self.binding, self.fingerprint, predicate, value])

    def page_key(self, page: VerifiedPage) -> str:
        return self.key("admitted_members", page.model_dump(mode="json"))

    def pending_page(self, progress: VerificationProgress) -> PendingPageProof:
        return self.pending.setdefault(id(progress), PendingPageProof(progress))


def proof_binding(context: KnowledgeRequestContext) -> str:
    return digest(
        [
            id(context),
            current_tenant_db_alias(),
            str(context.organization_id),
            str(context.actor_id),
            context.permission_scope,
            context.access_grants,
            context.purpose,
            context.request_id,
            identity_format(),
        ]
    )


def begin_operation_proofs(context: KnowledgeRequestContext, opening: str) -> OperationProofs:
    proofs = OperationProofs(context, proof_binding(context), opening)
    memo = request_memo(context, "operation_proofs")
    if memo is None:
        raise CatalogChanged("Operation-local memo required")
    memo["completed"] = proofs
    return proofs


def operation_proofs(context: KnowledgeRequestContext) -> OperationProofs | None:
    memo = request_memo(context, "operation_proofs")
    proofs = memo.get("completed") if memo is not None else None
    if not isinstance(proofs, OperationProofs):
        return None
    if proofs.context is not context or proofs.binding != proof_binding(context):
        raise CatalogChanged("Operation proof context changed")
    return proofs


def _compile_queryset_sql(queryset: QuerySet) -> tuple[str, str, tuple]:
    """Compile ``queryset`` against its own database alias, never ``DEFAULT_DB_ALIAS``.

    Django's ``Query.sql_with_params()`` hard-codes ``DEFAULT_DB_ALIAS``, which raises
    ``ValueError: Subqueries aren't allowed across different databases`` whenever a
    Tier-2 dedicated tenant queryset (``.using(tenant_alias)``) embeds a subquery bound
    to the same tenant alias.
    """
    alias = queryset.db
    sql, params = queryset.query.get_compiler(using=alias).as_sql()
    return alias, sql, params


def predicate_material(
    context: KnowledgeRequestContext,
    revisions: list[uuid.UUID],
    *,
    historical: bool = False,
    recent: bool = False,
) -> dict[uuid.UUID, ClaimMeta]:
    """Read unseen exact revisions through the full predicate, retaining only its output.

    The computed identity is retained here. An indexed consumer must discover its
    complete scoped key membership separately; an ID window never proves a page.
    No row, absence, or complete enumeration here is a completed authority proof.
    """
    proofs = operation_proofs(context)
    predicate = ["claim_metadata_rows.v1", historical, CATALOG_RECENT_REVISIONS if recent else None]
    keys = (
        {
            revision: proofs.key("predicate_read", [predicate, str(revision)])
            for revision in revisions
        }
        if proofs
        else {}
    )
    unknown = [
        revision
        for revision in dict.fromkeys(revisions)
        if proofs is None or keys[revision] not in proofs.predicate_reads
    ]
    found: dict[uuid.UUID, ClaimMeta] = {}
    if unknown:
        memo = request_memo(context, "predicate_material_sql")
        sql_key = digest([predicate, current_tenant_db_alias()])
        compiled = memo.get(sql_key) if memo is not None else None
        if compiled is None:
            marker: list[uuid.UUID] = []
            rows = claim_metadata_rows(context, historical=historical).order_by()
            if recent and CATALOG_RECENT_REVISIONS is not None:
                rows = rows.filter(id__in=recent_revision_window(context))
            rows = rows.extra(
                where=[f'"{AcceptedKnowledgeRevision._meta.db_table}"."id" = ANY(%s)'],
                params=[marker],
            )
            compiled_alias, sql, params = _compile_queryset_sql(rows)
            compiled = (
                compiled_alias,
                sql,
                params,
                next(i for i, value in enumerate(params) if value is marker),
            )
            if memo is not None:
                memo[sql_key] = compiled
        alias, sql, params, slot = compiled
        bound = list(params)
        bound[slot] = unknown
        with connections[alias].cursor() as cursor:
            cursor.execute(sql, bound)
            columns = tuple(column[0] for column in cursor.description)
            if set(columns) != set(ClaimMeta.model_fields) or len(columns) != len(
                ClaimMeta.model_fields
            ):
                raise CatalogChanged("Predicate material projection changed")
            staged = [
                ClaimMeta.model_validate(dict(zip(columns, row, strict=True)))
                for row in cursor.fetchall()
            ]
        found = {row.id: row for row in staged}
        if proofs is not None:
            # Publish only after the whole result validates, including known absence.
            proofs.predicate_reads.update({keys[r]: PredicateRead(found.get(r)) for r in unknown})
            for revision in unknown:
                mode = (revision, historical)
                proofs.predicate_executions[mode] = proofs.predicate_executions.get(mode, 0) + 1
    if proofs is not None:
        proofs.material_hits += len(keys) - len(unknown)
        found = {
            r: read.metadata
            for r, key in keys.items()
            if (read := proofs.predicate_reads[key]).metadata is not None
        }
    for row in found.values():
        require_fresh(earlier(row.current_deadline, row.retention_until))
    return found


def complete_claim(
    context: KnowledgeRequestContext,
    progress: ClaimProgress,
    row: ClaimMeta,
    evidence: list[uuid.UUID] | None,
    expiry: datetime | None,
) -> tuple[bool, datetime | None]:
    proofs = operation_proofs(context)
    if proofs is not None:
        if evidence is not None:
            proofs.evidence[row.source_revision_id] = tuple(evidence)
        proofs.claims[(row.id, progress.historical)] = CompletedClaim(
            row, tuple(evidence) if evidence is not None else None, expiry
        )
    return True, expiry


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()
    ).hexdigest()


def member_digest(previous: str, ordinal: int, revision_id: uuid.UUID, payload_hash: str) -> str:
    return digest([previous, "accepted_member.v1", ordinal, [str(revision_id), payload_hash]])


def earlier(left: datetime | None, right: datetime | None) -> datetime | None:
    return min(left, right) if left and right else left or right


IDENTITY_KEYS_TTL_SECONDS = 300


def _identity_keys_marker(context: KnowledgeRequestContext, alias: str) -> str | None:
    """The self-heal completion marker for this library version, or ``None`` without a guard."""

    try:
        version = fingerprint(context)
    except CatalogChanged:
        return None
    return f"library-search:identity-keys:{alias}:{context.organization_id}:{version}"


#: SQLSTATE of a serialization failure. Under a pinned snapshot a statement that
#: writes a row a newer, invisible transaction already changed (an identity-key
#: self-heal racing another reader, a deadline roll-forward racing a writer) fails
#: with it: the library moved under this read, which is what ``CatalogChanged`` says.
SERIALIZATION_FAILURE = "40001"


def _serialization_failure(exc: OperationalError) -> bool:
    cause = exc.__cause__
    return SERIALIZATION_FAILURE in {
        getattr(cause, "pgcode", None),
        getattr(cause, "sqlstate", None),
    }


@contextmanager
def read_leg(context: KnowledgeRequestContext) -> Iterator[str]:
    """One catalog read leg: the organization bound, JIT off, identity keys complete.

    ADR 0018: a leg that owns its transaction reads one pinned snapshot
    (REPEATABLE READ). Every statement of the request then sees the library as it
    was when the read began, so a guarded write that commits during the read --
    research publication, an enrollment, the integration mirror -- cannot void it:
    the opening and closing version readings come from the same snapshot. A change
    between two requests still fails closed, because a continuation compares the
    version its token recorded with the current one. A leg inside a caller's
    transaction cannot change that transaction's isolation: an HTTP catalog GET is
    pinned by the RLS middleware before its bind (``tenancy.rls``); any other
    caller's transaction reads as before.
    """

    _validate_context(context, write=False)
    alias = current_tenant_db_alias()
    connection = connections[alias]
    pinned = connection.vendor == "postgresql" and not connection.in_atomic_block
    try:
        with ExitStack() as stack:
            if pinned:
                stack.enter_context(transaction.atomic(using=alias))
                with connection.cursor() as cursor:
                    # Must be the transaction's first statement; the bind below
                    # joins this transaction instead of opening its own.
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            stack.enter_context(bound_organization_leg(context.organization_id, using=alias))
            # A bound caller still needs a savepoint for a refused read.
            stack.enter_context(transaction.atomic(using=alias))
            with connection.cursor() as cursor:
                # JIT compiles the large identity expression for a statement that then
                # returns one row: ~2.2 s measured against a 10 ms execution. The setting
                # is transaction-local and restored, because this leg may sit inside a
                # caller's transaction.
                cursor.execute("SELECT current_setting('jit'), set_config('jit', 'off', true)")
                previous_jit = cursor.fetchone()[0]
            # A read that joins the identity-key table would drop, without a sound, any
            # revision that has no key row; write those rows first (a no-op once complete).
            # The completeness check is an anti-join over every revision of the organization
            # (2,175 ms cold / 184-708 ms warm measured on the cell), so a completed check is
            # remembered per (database, organization, library fingerprint) for five minutes:
            # every write that could add a revision bumps the fingerprint, and the marker is
            # written only after this transaction commits, so a rollback that loses the key
            # rows cannot leave a marker behind. Without a usable fingerprint the check always
            # runs (the old behaviour).
            marker = _identity_keys_marker(context, alias)
            if marker is None or cache.get(marker) is None:
                ensure_identity_keys(context.organization_id, using=alias)
                if marker is not None:
                    transaction.on_commit(
                        lambda: cache.set(marker, 1, IDENTITY_KEYS_TTL_SECONDS), using=alias
                    )
            yield alias
            # Restore only on a normal exit. After a failed statement Postgres has aborted
            # the transaction even when Django's ``needs_rollback`` is still false, so a
            # statement here would raise InFailedSqlTransaction and replace the error the
            # caller must see. The setting is transaction-local, so a failed body loses it
            # with its transaction.
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('jit', %s, true)", [previous_jit])
    except OperationalError as exc:
        # Raised only under REPEATABLE READ: this leg's own pin, or the request-level
        # pin the RLS middleware sets for catalog GETs (tenancy.rls).
        if _serialization_failure(exc):
            logger.info(
                "catalog read lost a serialization race organization=%s alias=%s",
                context.organization_id,
                alias,
            )
            raise CatalogChanged("Library changed; refresh the read") from exc
        raise


class ScopedRowVersion(Func):
    """Private physical marker on the compiled scoped table, never a logical revision."""

    output_field = CharField()

    def as_sql(self, compiler, connection, **extra_context):
        column = self.source_expressions[0]
        if not isinstance(column, Col) or connection.vendor != "postgresql":
            raise CatalogChanged("Physical read guard unavailable")
        alias = compiler.quote_name_unless_alias(column.alias)
        return f'{alias}."xmin"::text', []


def physical_guard(context: KnowledgeRequestContext, page_id: uuid.UUID) -> PhysicalReadGuard:
    alias = current_tenant_db_alias()
    configuration = alias_connection_fingerprint(alias)
    if connections[alias].vendor != "postgresql" or not configuration:
        raise CatalogChanged("Physical read guard unavailable")
    row = (
        scoped(BrainPage, context)
        .filter(id=page_id, status="accepted")
        .annotate(
            database=Func(function="current_database", output_field=CharField()),
            server=Cast(Func(function="inet_server_addr", output_field=CharField()), CharField()),
            port=Func(function="inet_server_port", output_field=IntegerField()),
            incarnation=Func(function="pg_postmaster_start_time", output_field=DateTimeField()),
            recovery=Func(function="pg_is_in_recovery", output_field=BooleanField()),
        )
        .values("database", "server", "port", "incarnation", "recovery")
        .first()
    )
    if row is None:
        raise KnowledgeNotFound("Page unavailable")
    if (
        not isinstance(row["database"], str)
        or not row["database"]
        or not isinstance(row["server"], str)
        or not row["server"]
        or type(row["port"]) is not int
        or not 1 <= row["port"] <= 65535
        or not isinstance(row["incarnation"], datetime)
        or row["recovery"] is not False
    ):
        raise CatalogChanged("Physical read guard unavailable")
    return PhysicalReadGuard(
        alias=alias, configuration_hash=configuration, incarnation_hash=digest(row)
    )


def json_kind(expression):
    return Func(expression, function="jsonb_typeof", output_field=CharField())


def safe_array_length(expression):
    return Case(
        When(
            Exact(json_kind(expression), Value("array")),
            then=Func(expression, function="jsonb_array_length", output_field=IntegerField()),
        ),
        default=Value(None),
        output_field=IntegerField(),
    )


def scalar(
    rows: QuerySet[M], expression, offset: int, budget: Budget, *, maximum: int = TEXT_BLOCK
) -> Scalar | None:
    if offset < 0:
        raise ValueError("Negative scalar offset")
    characters = min(TEXT_BLOCK, maximum, budget.text_bytes // 6)
    if characters < 1 or not budget.take():
        return None
    row = (
        rows.annotate(fragment=Substr(expression, offset + 1, characters), total=Length(expression))
        .values("fragment", "total")
        .first()
    )
    if row is None:
        raise KnowledgeNotFound("Page unavailable")
    result = Scalar.model_validate(row)
    budget.text_bytes -= len(JSONRenderer().render(result.fragment)) - 2
    return result


def recent_revision_window(context: KnowledgeRequestContext) -> QuerySet[AcceptedKnowledgeRevision]:
    """Ids of the organization's newest accepted revisions, at most the window."""
    return (
        scoped(AcceptedKnowledgeRevision, context)
        .order_by("-created_at", "-id")
        .values("id")[:CATALOG_RECENT_REVISIONS]
    )


def recent_window_truncated(context: KnowledgeRequestContext) -> bool:
    """True when the organization holds accepted revisions older than the window."""
    if CATALOG_RECENT_REVISIONS is None:
        return False
    held = scoped(AcceptedKnowledgeRevision, context).order_by().values("id")
    return held[: CATALOG_RECENT_REVISIONS + 1].count() > CATALOG_RECENT_REVISIONS


def live_sources(context: KnowledgeRequestContext) -> QuerySet[KnowledgeObject]:
    return (
        scoped(KnowledgeObject, context)
        .filter(status="active", deleted_at__isnull=True)
        .filter(Q(retention_until__isnull=True) | Q(retention_until__gt=timezone.now()))
        .filter(
            ~Exists(
                scoped(KnowledgeTombstone, context).filter(
                    provider_key=OuterRef("provider_key"),
                    source_ref=OuterRef("source_ref"),
                )
            )
        )
    )


def claim_rows(
    context: KnowledgeRequestContext, *, historical: bool = False, reflection_inputs: bool = False
) -> QuerySet[AcceptedKnowledgeRevision]:
    """The eligible claim rows. Built once per memoized request; callers only derive from it."""

    return memoized_queryset(
        context,
        ("claim_rows", historical, reflection_inputs),
        lambda: _build_claim_rows(
            context, historical=historical, reflection_inputs=reflection_inputs
        ),
    )


def _build_claim_rows(
    context: KnowledgeRequestContext, *, historical: bool = False, reflection_inputs: bool = False
) -> QuerySet[AcceptedKnowledgeRevision]:
    projections = (
        _eligible_projections(context, using=current_tenant_db_alias())
        .filter(
            Q(required_access_grants=[])
            | Q(required_access_grants__contained_by=list(context.access_grants))
        )
        .filter(id=OuterRef("projection_id"))
    )
    if not historical:
        # The outer row must be this projection's current revision. Carry that
        # equality into each point lookup instead of resolving an unconstrained
        # current revision repeatedly for the same candidate.
        projections = projections.filter(current_revision_id=OuterRef("id"))
    source = live_sources(context).filter(id=OuterRef("_source_object"))
    policy = scoped(KnowledgeAccessPolicy, context).filter(
        id=OuterRef("access_policy_id"),
        policy_hash=OuterRef("access_policy_hash"),
        required_grants__contained_by=list(context.access_grants),
    )
    rows = (
        claim_lineage(context)
        .alias(
            _current=point_value(projections, "current_revision_id"),
            _policy_ref=point_value(projections, "access_policy_ref"),
        )
        .filter(_current__isnull=False, _source_object=point_value(source, "id"))
        .exclude(id__in=scoped(AcceptedKnowledgeInvalidation, context).values("revision_id"))
        .exclude(
            projection_id__in=scoped(AcceptedKnowledgeRetraction, context).values("projection_id")
        )
        .filter(
            Q(access_policy_id__isnull=True, access_policy_hash="", _policy_ref="")
            | Q(access_policy_id=point_value(policy, "id"))
        )
    )
    if not historical:
        rows = rows.filter(id=F("_current"), _source_revision=F("_source_current")).filter(
            Q(valid_until__isnull=True) | Q(valid_until__gt=timezone.now())
        )
    if historical:
        # Verify only this historical row's current revision, with full current
        # authority. An IN set can prove every unrelated revision in the org.
        current = claim_rows(context).filter(id=OuterRef("_current"))
        rows = rows.alias(_eligible_current_id=point_value(current, "id")).filter(
            _eligible_current_id__isnull=False
        )
    if reflection_inputs:
        return rows.exclude(_compiler="organization_knowledge_reflection").exclude(
            claim_type="reflection_finding"
        )
    inputs = scoped(KnowledgeCandidateInput, context).filter(candidate_id=OuterRef("candidate_id"))
    valid_inputs = claim_rows(context, reflection_inputs=True).filter(
        id=OuterRef("accepted_revision_id"), candidate_hash=OuterRef("integrity_hash")
    )
    # A nullable scalar keeps full eligibility correlated to this exact input;
    # EXISTS may become a hashed eligible set for the entire organization.
    invalid_inputs = inputs.alias(_eligible_reflection_id=point_value(valid_inputs, "id")).filter(
        Q(_eligible_reflection_id__isnull=True) | Q(position__gte=OuterRef("_reflection_count"))
    )
    actual = (
        inputs.order_by()
        .values("candidate_id")
        .annotate(
            manifest=JSONBAgg(
                JSONObject(
                    accepted_revision_id=Cast("accepted_revision_id", CharField()),
                    role=F("role"),
                    integrity_hash=F("integrity_hash"),
                ),
                ordering="position",
            )
        )
        .values("manifest")
    )
    manifest = KeyTransform("reflection_inputs", F("_derivation"))
    return rows.annotate(
        _reflection_kind=json_kind(manifest),
        _reflection_count=safe_array_length(manifest),
        _actual_inputs=Subquery(actual),
        _invalid_inputs=Exists(invalid_inputs),
    ).filter(
        (~Q(_compiler="organization_knowledge_reflection") & ~Q(claim_type="reflection_finding"))
        | Q(
            _compiler="organization_knowledge_reflection",
            _reflection_kind="array",
            _reflection_count__gte=1,
            _reflection_count__lte=100,
            _invalid_inputs=False,
            _actual_inputs=manifest,
        )
    )


def identity_rows(
    context: KnowledgeRequestContext,
    *,
    historical: bool = False,
    projections: QuerySet[AcceptedKnowledgeProjection] | None = None,
    recent: bool = False,
    indexed: bool = False,
):
    """Identity-keyed claim rows.

    ``recent`` limits them to the newest revisions when a window is configured.
    ``indexed`` reads the key from the stored identity-key table instead of computing it
    for every row: an INNER JOIN carrying the organization predicate, which is what lets
    the planner walk the key index in order and stop at the first row (the ORM's default
    LEFT JOIN without it planned a 491 s scan). Use it where rows are found BY key; a read
    that names a revision by id gains nothing and keeps the computed key.
    """
    if projections is None and not recent:
        return memoized_queryset(
            context,
            ("identity_rows", historical, indexed),
            lambda: _build_identity_rows(
                context, historical=historical, projections=None, recent=False, indexed=indexed
            ),
        )
    return _build_identity_rows(
        context, historical=historical, projections=projections, recent=recent, indexed=indexed
    )


def _build_identity_rows(
    context: KnowledgeRequestContext,
    *,
    historical: bool,
    projections: QuerySet[AcceptedKnowledgeProjection] | None,
    recent: bool,
    indexed: bool,
):
    projection = scoped(AcceptedKnowledgeProjection, context).filter(id=OuterRef("projection_id"))
    rows = (
        claim_rows(context, historical=historical)
        if projections is None
        else scoped(AcceptedKnowledgeRevision, context).filter(
            id=point_value(projections.filter(id=OuterRef("projection_id")), "current_revision_id")
        )
    )
    if recent and CATALOG_RECENT_REVISIONS is not None:
        rows = rows.filter(id__in=recent_revision_window(context))
    if indexed:
        rows = rows.filter(
            identity_key_row__organization_id=context.organization_id,
            identity_key_row__identity_key__isnull=False,
        )
        rows = annotate_identity(rows, projection, key="_computed_key")
        return rows.annotate(_key=F("identity_key_row__identity_key")).order_by("_key", "id")
    return annotate_identity(rows, projection).order_by("_key", "id")


IDENTITY_CANDIDATE_BATCH = 200
IDENTITY_CANDIDATE_BATCH_MAX = 5000
#: Candidate (key, revision) pairs one population batch reads. The batch loader used
#: to ask for ``SELECT DISTINCT identity_key`` over the eligible claim rows, which
#: cannot stop at the first N keys: Postgres has to evaluate the eligibility predicate
#: for every revision before it can dedupe and order, and planned that as a Nested Loop
#: with a join filter over the identity-key table (measured here: a 5000-revision
#: library removed 12.5M candidate pairs and read 419k buffers for one 48-key batch;
#: 4.0 s on the deployed cell for 17,876 keys). Reading candidate pairs from the key
#: index in order and testing exactly those revisions by primary key is the same two
#: statements ``next_indexed_identity`` already uses, so a batch is O(batch).
IDENTITY_KEY_WINDOW = 96
IDENTITY_KEY_WINDOW_MAX = 5000


def _identity_key_window(
    context: KnowledgeRequestContext,
    *,
    after: str,
    position: tuple[str, uuid.UUID] | None,
    batch: int,
):
    """One ordered window of stored (identity key, revision) pairs, no eligibility yet.

    The ordinary arm is an index-only scan of ``ok_identity_key_scan_idx``. Keys too
    long for that partial index come from the overflow arm, and UNION ALL keeps
    PostgreSQL applying one collation to both arms and to the merge.
    """
    keys = AcceptedKnowledgeIdentityKey.objects.using(current_tenant_db_alias()).filter(
        organization_id=context.organization_id, identity_key__isnull=False
    )
    window = keys
    if position is not None:
        window = window.filter(
            Q(identity_key__gt=position[0])
            | Q(identity_key=position[0], revision_id__gt=position[1])
        )
    elif after:
        window = window.filter(identity_key__gt=after)
    key_bytes = Func("identity_key", function="octet_length", output_field=IntegerField())
    ordinary = window.filter(LessThanOrEqual(key_bytes, Value(2000)))
    overflow = window.filter(GreaterThan(key_bytes, Value(2000)))

    def arm(rows, limit=batch):
        return rows.order_by("identity_key", "revision_id").values_list(
            "identity_key", "revision_id"
        )[:limit]

    return (
        arm(ordinary).union(arm(overflow), all=True).order_by("identity_key", "revision_id")[:batch]
    )


def eligible_revision_ids(
    context: KnowledgeRequestContext, revisions: list[uuid.UUID]
) -> set[uuid.UUID]:
    """The ids among ``revisions`` that ``claim_rows`` (and the recent window) admit.

    Same predicate as ``claim_rows(context).filter(id__in=revisions)``. On a memoized
    request the statement is compiled once with an array parameter for the ids and then
    executed per window, because the ORM compile of the eligibility predicate costs more
    than the database does to run it. Without the memo the plain queryset path runs.
    """

    if operation_proofs(context) is not None:
        return set(predicate_material(context, revisions, recent=True))

    # This result is a set. Model display ordering joins and sorts projections
    # for no consumer, turning each ID window into a repeated projection scan.
    memo = request_memo(context, "eligible_ids_sql")
    if memo is None:
        eligible = claim_rows(context).filter(id__in=revisions).order_by()
        if CATALOG_RECENT_REVISIONS is not None:
            eligible = eligible.filter(id__in=recent_revision_window(context))
        return set(eligible.values_list("id", flat=True))
    memo_key = (current_tenant_db_alias(), CATALOG_RECENT_REVISIONS)
    if memo_key not in memo:
        marker: list[uuid.UUID] = []
        queryset = claim_rows(context).order_by()
        if CATALOG_RECENT_REVISIONS is not None:
            queryset = queryset.filter(id__in=recent_revision_window(context))
        queryset = queryset.extra(
            where=[f'"{AcceptedKnowledgeRevision._meta.db_table}"."id" = ANY(%s)'],
            params=[marker],
        ).values_list("id", flat=True)
        compiled_alias, sql, params = _compile_queryset_sql(queryset)
        memo[memo_key] = (
            compiled_alias,
            sql,
            list(params),
            next(index for index, value in enumerate(params) if value is marker),
        )
    alias, sql, params, slot = memo[memo_key]
    bound = list(params)
    bound[slot] = list(revisions)
    with connections[alias].cursor() as cursor:
        cursor.execute(sql, bound)
        return {row[0] for row in cursor.fetchall()}


@dataclass(frozen=True)
class CandidateScan:
    """Committed pair position, independent of the delivered page cursor."""

    proofs: OperationProofs
    scope: str
    after: str
    position: tuple[str, uuid.UUID] | None = None
    pairs: tuple[tuple[str, uuid.UUID], ...] = ()
    visible: frozenset[uuid.UUID] = frozenset()
    offset: int = 0
    exhausted: bool = False
    last_key: str | None = None


@dataclass(frozen=True)
class CandidateSelection:
    keys: tuple[str, ...]
    scan: CandidateScan


def select_identity_keys(
    context: KnowledgeRequestContext, scan: CandidateScan, scope: str, limit: int
) -> CandidateSelection:
    """Stage consumption; the caller commits it only with the material batch.

    Retained pairs already passed the full eligibility predicate. Page membership
    still comes from the complete member query, including revisions beyond a window.
    Ordering and overflow merge remain entirely in the database query.
    """
    from dataclasses import replace

    if operation_proofs(context) is not scan.proofs or scope != scan.scope:
        raise CatalogChanged("Candidate scan belongs to another read")
    keys: list[str] = []
    batch = max(limit * 2, IDENTITY_KEY_WINDOW)
    while len(keys) < limit:
        if scan.offset == len(scan.pairs):
            if scan.exhausted:
                break
            pairs = tuple(
                _identity_key_window(context, after=scan.after, position=scan.position, batch=batch)
            )
            visible = (
                frozenset(eligible_revision_ids(context, [revision for _, revision in pairs]))
                if pairs
                else frozenset()
            )
            scan = replace(
                scan,
                pairs=pairs,
                visible=visible,
                offset=0,
                position=pairs[-1] if pairs else scan.position,
                exhausted=len(pairs) < batch,
            )
            batch = min(batch * 2, IDENTITY_KEY_WINDOW_MAX)
            if not pairs:
                break
        key, revision = scan.pairs[scan.offset]
        scan = replace(scan, offset=scan.offset + 1)
        if revision in scan.visible and key != scan.last_key:
            keys.append(key)
            scan = replace(scan, last_key=key)
    return CandidateSelection(tuple(keys), scan)


def indexed_identity_keys(context: KnowledgeRequestContext, after: str, limit: int) -> list[str]:
    """The first ``limit`` eligible identity keys after ``after``, in key order.

    Exactly the keys the DISTINCT-over-claim-rows read returned, read in two statements
    per window instead of one statement over the whole eligible population: candidate
    pairs from the key index, then eligibility for those revision ids by primary key.
    Eligibility is ``claim_rows`` itself, so a key is returned only when a claim row the
    single-page read would show carries it -- the batched read cannot see more.

    Only whole keys advance the window. A candidate is kept only after its revision is
    proven eligible, and a window that stops mid-key cannot hide a later eligible
    revision of an earlier key, because every key collected before the window's last
    examined pair has been decided and the cursor resumes strictly after the last
    collected key.
    """
    if limit < 1:
        return []
    collected: list[str] = []
    seen: set[str] = set()
    position: tuple[str, uuid.UUID] | None = None
    batch = max(limit * 2, IDENTITY_KEY_WINDOW)
    while True:
        candidates = list(
            _identity_key_window(context, after=after, position=position, batch=batch)
        )
        if not candidates:
            return collected
        visible = eligible_revision_ids(context, [revision for _, revision in candidates])
        for key, revision in candidates:
            if revision in visible and key not in seen:
                seen.add(key)
                collected.append(key)
                if len(collected) == limit:
                    return collected
        if len(candidates) < batch:
            return collected
        position = candidates[-1]
        batch = min(batch * 2, IDENTITY_KEY_WINDOW_MAX)


def next_indexed_identity(context: KnowledgeRequestContext, after: str) -> str | None:
    """The first identity key after ``after`` that has an eligible member, in key order.

    Candidates combine disjoint ordinary-index and overflow windows in full
    (key, revision) database order. Overflow may scan and sort its heap subset.
    Eligibility is then checked for exactly those revision ids by
    primary key, the same literal-id-list shape ``claim_members`` uses. A single
    statement that joined the two planned a Nested Loop that materialised every eligible
    revision of the organization (4-8 s on 120k) because the planner underestimates the
    correlated eligibility filters; this shape does not depend on that estimate. A run of
    ineligible candidates (non-current revisions, retracted claims) doubles the batch
    instead of looping one small step at a time.
    """
    position: tuple[str, uuid.UUID] | None = None
    batch = IDENTITY_CANDIDATE_BATCH
    while True:
        # UNION ALL preserves duplicates; PostgreSQL applies the same collation to
        # both arms and to the final merge. Overflow may still scan/sort its rows.
        candidates = list(
            _identity_key_window(context, after=after, position=position, batch=batch)
        )
        if not candidates:
            return None
        visible = eligible_revision_ids(context, [revision for _, revision in candidates])
        for key, revision in candidates:
            if revision in visible:
                return key
        if len(candidates) < batch:
            return None
        position = candidates[-1]
        batch = min(batch * 2, IDENTITY_CANDIDATE_BATCH_MAX)


def claim_metadata_rows(
    context: KnowledgeRequestContext, *, historical: bool = False, indexed: bool = False
):
    manifest = KeyTransform("reflection_inputs", F("_derivation"))
    current = (
        claim_lineage(context)
        .filter(id=OuterRef("_current"))
        .annotate(deadline=Least("valid_until", "_retention"))
    )
    rows = identity_rows(context, historical=historical, indexed=indexed).annotate(
        source_revision_id=F("_source_revision"),
        source_ref=F("_source_ref"),
        compiler=F("_compiler"),
        # Current eligibility already proves this row is the current revision.
        # Historical selections still follow the current revision's deadline.
        current_deadline=(
            point_value(current, "deadline") if historical else Least("valid_until", "_retention")
        ),
        retention_until=F("_retention"),
        key=F("_key"),
        kind=F("_kind"),
        subject=F("_subject"),
        reflection_kind=json_kind(manifest),
        reflection_count=safe_array_length(manifest),
        brain_page_kind=json_kind(KeyTransform("brain_page_id", "payload")),
        brain_page_length=Length(KeyTextTransform("brain_page_id", "payload")),
        brain_page_ref=Substr(KeyTextTransform("brain_page_id", "payload"), 1, 256),
    )
    return rows.values(*ClaimMeta.model_fields)


def enable_request_memo(context: KnowledgeRequestContext) -> KnowledgeRequestContext:
    """Turn on read memoization for this context instance. Call it for a read-only request.

    A graph or backlinks walk reads the same claim, evidence and target rows once per edge
    that touches them. With the memo on, a repeat read of an id already read in this
    request is answered from it, so the ORM builds and the database runs each distinct read
    once. The memo is attached to this context instance, never shared by equal contexts,
    and it is off unless a read-only entry point turns it on, so a caller that writes and
    then reads again with one context still sees its own writes.
    """

    if "_request_memos" not in context.__dict__:
        object.__setattr__(context, "_request_memos", {})
    return context


def request_memo(context: KnowledgeRequestContext, name: str) -> dict | None:
    memos = context.__dict__.get("_request_memos")
    return None if memos is None else memos.setdefault(name, {})


def memoized_queryset(context: KnowledgeRequestContext, key, build):
    """The built queryset for ``key``, built once per memoized request.

    Building these annotated querysets costs tens of milliseconds of ORM work and does not
    depend on the id a caller then filters by. Callers must derive from it with
    ``filter()``/``values_list()`` (each clones) and never evaluate it directly.
    """

    memo = request_memo(context, "querysets")
    if memo is None:
        return build()
    scoped_key = (current_tenant_db_alias(), key)
    if scoped_key not in memo:
        memo[scoped_key] = build()
    return memo[scoped_key]


def claim_metadata(
    context: KnowledgeRequestContext, revision_id: uuid.UUID, *, historical: bool = False
) -> ClaimMeta | None:
    proofs = operation_proofs(context)
    completed = proofs.claims.get((revision_id, historical)) if proofs else None
    if proofs is not None and completed is not None:
        proofs.hits += 1
        require_fresh(completed.expiry)
        return completed.metadata
    if proofs is not None:
        proofs.misses += 1
    if proofs is not None:
        return predicate_material(context, [revision_id], historical=historical).get(revision_id)
    memo = request_memo(context, "claim_metadata")
    memo_key = (revision_id, historical)
    if memo is not None and memo_key in memo:
        return memo[memo_key]
    rows = memoized_queryset(
        context,
        ("claim_metadata_rows", historical),
        lambda: claim_metadata_rows(context, historical=historical),
    )
    row = rows.filter(id=revision_id).first()
    meta = ClaimMeta.model_validate(row) if row else None
    if memo is not None:
        memo[memo_key] = meta
    return meta


def evidence_progress(
    context: KnowledgeRequestContext, row: ClaimMeta, after: uuid.UUID | None, budget: Budget
) -> tuple[uuid.UUID | None, bool]:
    limit = min(BATCH, budget.rows)
    if not limit:
        return after, False
    proofs = operation_proofs(context)
    completed = proofs.evidence.get(row.source_revision_id) if proofs else None
    if proofs is not None and completed is not None:
        ids = [identity for identity in completed if after is None or identity > after][:limit]
        budget.take(len(ids))
        proofs.hits += 1
        return ids[-1] if ids else after, len(ids) < limit
    if proofs is not None:
        proofs.misses += 1
    memo = request_memo(context, "evidence_page")
    memo_key = (row.source_revision_id, after, limit)
    if memo is not None and memo_key in memo:
        ids = memo[memo_key]
    else:
        evidence = scoped(KnowledgeEvidence, context).filter(revision_id=row.source_revision_id)
        if after:
            evidence = evidence.filter(id__gt=after)
        ids = list(evidence.order_by("id").values_list("id", flat=True)[:limit])
        if memo is not None:
            memo[memo_key] = ids
    budget.take(len(ids))
    return ids[-1] if ids else after, len(ids) < limit


def evidence_index(
    context: KnowledgeRequestContext,
    revision_ids: list[uuid.UUID],
    budget: Budget,
) -> dict[uuid.UUID, list[uuid.UUID] | None]:
    """Evidence ids for many claims in one statement.

    ``evidence_progress`` reads one claim at a time, which is exact and resumable
    but costs a statement per claim. A catalog scan verifies a batch of pages at
    once, so the same rows are read for the whole batch. What the batch must not
    do is decide on the parent's behalf: a claim with ``BATCH`` or more ids may
    still have more, so it is reported as ``None`` and the caller keeps the
    resumable per-claim path for it. Only a finished enumeration is short.
    """
    wanted = sorted({revision_id for revision_id in revision_ids if revision_id})
    if not wanted:
        return {}
    grouped: dict[uuid.UUID, list[uuid.UUID]] = {revision_id: [] for revision_id in wanted}
    for revision_id, evidence_id in (
        scoped(KnowledgeEvidence, context)
        .filter(revision_id__in=wanted)
        .order_by("revision_id", "id")
        .values_list("revision_id", "id")
    ):
        grouped[revision_id].append(evidence_id)
    budget.take(sum(len(ids) for ids in grouped.values()))
    return {revision_id: ids if len(ids) < BATCH else None for revision_id, ids in grouped.items()}


def verify_claim(
    context: KnowledgeRequestContext,
    progress: ClaimProgress,
    budget: Budget,
    *,
    metadata: ClaimMeta | None = None,
    evidence: list[uuid.UUID] | None = None,
) -> tuple[bool | None, datetime | None]:
    """One-level registered reflection inputs; None means resume this exact parent.

    ``evidence`` is a complete enumeration already read by the caller (possibly
    empty). ``None`` means it was not read, or was too long to prove complete, and
    the claim is enumerated here as before. The decision is identical either way;
    only the read is shared.
    """
    if metadata is None and not budget.take():
        return None, None
    row = metadata or claim_metadata(context, progress.revision_id, historical=progress.historical)
    if row is not None and row.id != progress.revision_id:
        raise CatalogChanged("Library changed; refresh the read")
    if row is None:
        return False, None
    expiry = earlier(row.current_deadline, row.retention_until)
    reflected = row.compiler == "organization_knowledge_reflection"
    if not reflected and row.claim_type == "reflection_finding":
        return False, expiry
    if reflected and (
        row.reflection_kind != "array" or not row.reflection_count or row.reflection_count > 100
    ):
        return False, expiry
    if evidence is None:
        progress.evidence_after, complete = evidence_progress(
            context, row, progress.evidence_after, budget
        )
        if not complete:
            return None, expiry
    if not reflected:
        return complete_claim(context, progress, row, evidence, expiry)
    while progress.input_position < (row.reflection_count or 0):
        if not budget.take(3):
            return None, expiry
        manifest = KeyTransform(
            str(progress.input_position), KeyTransform("reflection_inputs", F("derivation"))
        )
        expected = (
            scoped(KnowledgeCandidate, context)
            .filter(id=row.candidate_id)
            .annotate(
                element_kind=json_kind(manifest),
                revision=Substr(KeyTextTransform("accepted_revision_id", manifest), 1, 37),
                role=Substr(KeyTextTransform("role", manifest), 1, 13),
                integrity=Substr(KeyTextTransform("integrity_hash", manifest), 1, 65),
            )
            .values("element_kind", "revision", "role", "integrity")
            .first()
        )
        item = (
            scoped(KnowledgeCandidateInput, context)
            .filter(candidate_id=row.candidate_id, position=progress.input_position)
            .values("accepted_revision_id", "role", "integrity_hash")
            .first()
        )
        if (
            not item
            or not expected
            or expected
            != {
                "element_kind": "object",
                "revision": str(item["accepted_revision_id"]),
                "role": item["role"],
                "integrity": item["integrity_hash"],
            }
        ):
            return False, expiry
        child = claim_metadata(context, item["accepted_revision_id"])
        if (
            child is None
            or child.compiler == "organization_knowledge_reflection"
            or child.claim_type == "reflection_finding"
            or item["integrity_hash"] != child.candidate_hash
        ):
            return False, expiry
        expiry = earlier(expiry, earlier(child.current_deadline, child.retention_until))
        progress.input_evidence_after, complete = evidence_progress(
            context, child, progress.input_evidence_after, budget
        )
        if not complete:
            return None, expiry
        progress.input_position += 1
        progress.input_evidence_after = None
    if not budget.take():
        return None, expiry
    if (
        scoped(KnowledgeCandidateInput, context)
        .filter(candidate_id=row.candidate_id, position__gte=row.reflection_count)
        .exists()
    ):
        return False, expiry
    return complete_claim(context, progress, row, evidence, expiry)


def article_rows(context: KnowledgeRequestContext, *, source_ref: str | None = None):
    rows = scoped(KnowledgeRevision, context).filter(
        knowledge_object_id__in=live_sources(context)
        .filter(provider_key=ARTICLE_PROVIDER_KEY, object_type=ARTICLE_OBJECT_TYPE)
        .values("id"),
        id=F("knowledge_object__current_revision_id"),
    )
    if source_ref is not None:
        # Resolve the requested source before any revision-level predicate. The
        # full live/current checks above still run for that exact revision.
        selected = live_sources(context).filter(
            provider_key=ARTICLE_PROVIDER_KEY,
            object_type=ARTICLE_OBJECT_TYPE,
            source_ref=source_ref,
        )
        rows = rows.filter(id=point_value(selected, "current_revision_id"))
    return rows


#: The guarded models and the columns that made them matter to a catalog read.
#: The database trigger now bumps on ANY insert, update or delete, a superset of
#: these columns, so the field lists document coverage instead of driving the
#: fingerprint. ``library_version.LIBRARY_GUARD_MODELS`` is the same model set in
#: table form; a test pins them together.
GUARD_FIELDS = (
    (
        AcceptedKnowledgeProjection,
        ("current_revision_id", "status", "access_policy_ref", "required_access_grants"),
    ),
    (
        AcceptedKnowledgeRevision,
        (
            "projection_id",
            "candidate_id",
            "payload_hash",
            "evidence_hash",
            "candidate_hash",
            "derivation_hash",
            "access_policy_hash",
            "valid_until",
        ),
    ),
    (KnowledgeObject, ("status", "current_revision_id", "deleted_at", "retention_until")),
    (KnowledgeRevision, ("knowledge_object_id", "content_hash")),
    (KnowledgeCandidate, ("source_revision_id", "candidate_hash", "derivation_hash")),
    (KnowledgeEvidence, ("revision_id",)),
    (KnowledgeAccessPolicy, ("policy_hash", "required_grants", "parent_policy_id")),
    (
        KnowledgeCandidateInput,
        ("candidate_id", "accepted_revision_id", "role", "position", "integrity_hash"),
    ),
    (KnowledgeTombstone, ("provider_key", "source_ref")),
    (AcceptedKnowledgeInvalidation, ("revision_id",)),
    (AcceptedKnowledgeRetraction, ("projection_id",)),
    (
        AcceptedKnowledgeRelationship,
        ("source_projection_id", "target_projection_id", "evidence_revision_id"),
    ),
    (BrainPage, ("status", "source_projection_id")),
    (BrainClaim, ("page_id", "status", "source_revision_id")),
    (BrainPageRevision, ("page_id", "version")),
    (Playbook, ("slug", "revision", "status")),
    (PlaybookSlot, ("playbook_id", "key")),
    (PlaybookSourceBinding, ("playbook_id", "slot_key")),
    (Brief, ("brief_ref", "revision", "playbook_id", "playbook_revision_ref")),
)


#: One primary-key lookup plus a fixed-size catalog count. The count is what
#: makes a missing trigger loud, and it rides in the same statement so the
#: version and the trigger set are read from one snapshot.
LIBRARY_VERSION_SQL = f"""SELECT v.version,
       v.next_deadline,
       (
         SELECT count(DISTINCT c.relname)
           FROM pg_trigger t
           JOIN pg_class c ON c.oid = t.tgrelid
          WHERE NOT t.tgisinternal
            AND t.tgname = %s
            AND t.tgenabled <> 'D'
            AND c.relnamespace = current_schema()::regnamespace
            AND c.relname = ANY(%s)
       ) AS installed
  FROM "{VERSION_TABLE}" v
 WHERE v.organization_id = %s
"""

LIBRARY_TRIGGER_COUNT_SQL = """
SELECT count(DISTINCT c.relname)
  FROM pg_trigger t
  JOIN pg_class c ON c.oid = t.tgrelid
 WHERE NOT t.tgisinternal
   AND t.tgname = %s
   AND t.tgenabled <> 'D'
   AND c.relnamespace = current_schema()::regnamespace
   AND c.relname = ANY(%s)
"""

#: Only reached when an organization has no version row yet. A row is created by
#: the first guarded write and by the migration backfill, so an absent row is
#: either a brand-new organization with an empty library, or a broken invariant.
#: This statement tells the two apart instead of inventing a version.
LIBRARY_EMPTY_SQL = (
    "SELECT EXISTS("
    + " UNION ALL ".join(
        f'(SELECT 1 FROM "{table}" WHERE organization_id = %s LIMIT 1)'
        for table in LIBRARY_GUARD_TABLES
    )
    + ")"
)

SEED_LIBRARY_VERSION_SQL = f"""
INSERT INTO "{VERSION_TABLE}" (organization_id, version, updated_at)
VALUES (%s, 0, statement_timestamp())
ON CONFLICT (organization_id) DO NOTHING
"""

#: A deadline that passed with no write is a library change the trigger could
#: not fire on. Roll the row forward exactly once per crossing: advance the
#: version and store the next future deadline, so every crossing is visible as
#: a version difference (the old aggregate's ``currently_valid`` columns
#: changed at each one). The hot path never runs this statement.
ADVANCE_DEADLINE_SQL = f"""
UPDATE "{VERSION_TABLE}" v
   SET version = v.version + 1,
       next_deadline = (
         SELECT min(deadline)
           FROM (
             SELECT min(valid_until) AS deadline
               FROM "{TIME_BEARING_TABLES[0]}"
              WHERE organization_id = %s
                AND valid_until > %s
             UNION ALL
             SELECT min(retention_until)
               FROM "{TIME_BEARING_TABLES[1]}"
              WHERE organization_id = %s
                AND retention_until > %s
           ) AS deadlines
       ),
       updated_at = statement_timestamp()
 WHERE v.organization_id = %s
   AND v.next_deadline IS NOT DISTINCT FROM %s
   AND v.next_deadline <= %s
RETURNING v.version, v.next_deadline
"""


def _undefined_relation(exc: ProgrammingError) -> bool:
    cause = exc.__cause__
    return "42P01" in {
        getattr(cause, "pgcode", None),
        getattr(cause, "sqlstate", None),
    }


def _library_version_row(alias: str, organization_id: uuid.UUID):
    with connections[alias].cursor() as cursor:
        cursor.execute(
            LIBRARY_VERSION_SQL,
            [TRIGGER_NAME, list(LIBRARY_GUARD_TABLES), organization_id],
        )
        return cursor.fetchone()


def _installed_trigger_count(alias: str) -> int:
    with connections[alias].cursor() as cursor:
        cursor.execute(LIBRARY_TRIGGER_COUNT_SQL, [TRIGGER_NAME, list(LIBRARY_GUARD_TABLES)])
        return cursor.fetchone()[0]


def _advance_expired_deadline(alias: str, organization_id: uuid.UUID, observed_deadline):
    """Record one deadline crossing, or adopt a concurrent advance.

    Returns ``(version, next_deadline)``. The UPDATE is guarded by the observed
    deadline, so two readers racing the same crossing produce one bump; the
    loser adopts the winner's row instead of inventing a second one.
    """

    observed_now = timezone.now()
    with connections[alias].cursor() as cursor:
        cursor.execute(
            ADVANCE_DEADLINE_SQL,
            [
                organization_id,
                observed_now,
                organization_id,
                observed_now,
                organization_id,
                observed_deadline,
                observed_now,
            ],
        )
        advanced = cursor.fetchone()
    if advanced is not None:
        return advanced
    row = _library_version_row(alias, organization_id)
    if row is None:
        logger.error(
            "library version row vanished for organization %s on %s",
            organization_id,
            alias,
        )
        raise CatalogChanged("Library version guard unavailable")
    return row[0], row[1]


def _seed_empty_library(alias: str, organization_id: uuid.UUID):
    """Prove the library is empty, then record version 0 for this organization."""

    if _installed_trigger_count(alias) != len(LIBRARY_GUARD_TABLES):
        logger.error("library version trigger incomplete on %s", alias)
        raise CatalogChanged("Library version guard unavailable")
    with connections[alias].cursor() as cursor:
        cursor.execute(LIBRARY_EMPTY_SQL, [organization_id] * len(LIBRARY_GUARD_TABLES))
        if cursor.fetchone()[0]:
            logger.error(
                "library version row absent for organization %s with library rows on %s",
                organization_id,
                alias,
            )
            raise CatalogChanged("Library version guard unavailable")
        cursor.execute(SEED_LIBRARY_VERSION_SQL, [organization_id])
    row = _library_version_row(alias, organization_id)
    if row is None:
        logger.error(
            "library version row vanished for organization %s on %s",
            organization_id,
            alias,
        )
        raise CatalogChanged("Library version guard unavailable")
    return row


def fingerprint(context: KnowledgeRequestContext) -> str:
    """One indexed read of the organization's library version.

    Same signature and return type as the aggregate it replaced. A write that
    commits between the opening and closing call bumps the version, so the two
    readings differ and the caller raises ``CatalogChanged``. A deadline that
    passes with no write rolls the row forward once per crossing, so time-only
    changes are visible the same way. A missing trigger or a missing version row
    for a non-empty library refuses the read instead of returning a guard that
    merely looks stable.
    """

    alias = current_tenant_db_alias()
    organization_id = context.organization_id
    try:
        row = _library_version_row(alias, organization_id)
        if row is None:
            row = _seed_empty_library(alias, organization_id)
    except ProgrammingError as exc:
        if not _undefined_relation(exc):
            raise
        logger.error("library version guard unavailable on %s: %s", alias, exc)
        raise CatalogChanged("Library version guard unavailable") from exc
    version, next_deadline, installed = row
    if installed != len(LIBRARY_GUARD_TABLES):
        logger.error(
            "library version trigger incomplete for organization %s on %s (%s of %s)",
            organization_id,
            alias,
            installed,
            len(LIBRARY_GUARD_TABLES),
        )
        raise CatalogChanged("Library version guard unavailable")
    if next_deadline is not None and timezone.now() >= next_deadline:
        version, next_deadline = _advance_expired_deadline(alias, organization_id, next_deadline)
    return digest(["knowledge.library_version.v1", int(version)])


def claim_fingerprint(context: KnowledgeRequestContext, revision_id: uuid.UUID) -> str:
    """What a claim resolve depends on: that claim's own rows, never the whole library.

    ADR 0018. A citation opens one accepted claim. Its resolve answers which page
    holds the claim and whether the claim is still current, so its continuation is
    stale only when the claim's revision row, its projection's current revision and
    status, or the claim's invalidation or retraction changed. A write anywhere else
    in a busy library no longer voids an open citation. The page read that follows
    verifies the page itself, with its own guard.
    """

    revision = (
        scoped(AcceptedKnowledgeRevision, context)
        .filter(id=revision_id)
        .values_list(
            "projection_id",
            "payload_hash",
            "evidence_hash",
            "access_policy_hash",
            "valid_until",
            "projection__current_revision_id",
            "projection__status",
            "projection__required_access_grants",
        )
        .first()
    )
    if revision is None:
        return digest(["knowledge.claim_revision.v1", str(revision_id), None])
    invalidated = scoped(AcceptedKnowledgeInvalidation, context).filter(revision_id=revision_id).exists()
    retracted = (
        scoped(AcceptedKnowledgeRetraction, context).filter(projection_id=revision[0]).exists()
    )
    return digest(
        [
            "knowledge.claim_revision.v1",
            str(revision_id),
            [str(value) if value is not None else None for value in revision],
            invalidated,
            retracted,
        ]
    )


def require_fresh(expiry: datetime | None) -> None:
    if expiry and timezone.now() >= expiry:
        raise CatalogChanged("Library changed; refresh the read")


def save_state(
    context: KnowledgeRequestContext, state: PrivateState, *, count: int = 0
) -> tuple[str, wire.CatalogReceipt]:
    fresh = replace(context, request_id=f"wiki-catalog:{uuid.uuid4()}")
    metadata = state.model_dump(mode="json")
    if state.identity_format == "reference.v1":
        state.chain_deadline = min(state.chain_deadline, chain_deadline())
        retain_deadline(state.chain_deadline)
        metadata = checkpoint_state(state.model_dump(mode="json"), restore=False)
    receipt = _create_receipt(
        fresh, operation="wiki_catalog", object_count=count, metadata=metadata
    )
    require_fresh(state.recheck_after)
    token = signing.dumps(str(receipt.id), salt=TOKEN_SALT)
    return token, wire.CatalogReceipt(receipt_id=receipt.id, request_id=receipt.request_id)


def load_state(
    context: KnowledgeRequestContext,
    token: str,
    *,
    operation: str | None = None,
    query_hash: str | None = None,
    current_fingerprint: str | None = None,
    state_model: type[PrivateState] = PrivateState,
) -> PrivateState:
    try:
        receipt_id = uuid.UUID(signing.loads(token, salt=TOKEN_SALT, max_age=TOKEN_TTL))
    except (signing.BadSignature, ValueError, TypeError) as exc:
        raise KnowledgeNotFound("Page unavailable") from exc
    receipt = (
        scoped(KnowledgeAccessReceipt, context)
        .filter(id=receipt_id, actor_id=context.actor_id, operation="wiki_catalog")
        .values_list("metadata", flat=True)
        .first()
    )
    if (
        not isinstance(receipt, dict)
        or (operation and receipt.get("operation") != operation)
        or (query_hash and receipt.get("query_hash") != query_hash)
    ):
        raise KnowledgeNotFound("Page unavailable")
    stored_format = receipt.get("identity_format", "literal.v1")
    if stored_format != identity_format():
        raise KnowledgeNotFound("Page unavailable")
    if stored_format == "reference.v1":
        deadline = receipt.get("chain_deadline")
        if not isinstance(deadline, str):
            raise KnowledgeNotFound("Page unavailable")
        retain_deadline(datetime.fromisoformat(deadline))
        receipt = checkpoint_state(receipt, restore=True)
    state = state_model.model_validate(receipt)
    if state.grants_hash != digest(sorted(context.access_grants)):
        raise KnowledgeNotFound("Page unavailable")
    if (current_fingerprint and current_fingerprint != state.fingerprint) or (
        state.recheck_after and timezone.now() >= state.recheck_after
    ):
        raise CatalogChanged("Library changed; refresh the read")
    return state


def collection_state(
    token: str, fp: str, operation: wire.CollectionPurpose, query_hash: str
) -> wire.CollectionReadState:
    return wire.CollectionReadState(
        scope_token=token,
        library_fingerprint=fp,
        observed_at=timezone.now(),
        purpose=operation,
        query_hash=query_hash,
    )
