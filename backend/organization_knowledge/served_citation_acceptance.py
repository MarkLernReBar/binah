"""Served-citation acceptance over the corpus a tenant actually holds.

The acceptance question this module answers, in one sentence: *does the served
knowledge read that Aria uses return an accepted claim carrying the citation of
the record that claim came from?*

That question has a history worth stating here. Organizational Knowledge's
"served citation" criterion was held as NOT VERIFIED for a long time because a
tenant with no accepted knowledge has nothing to cite. A labelled fixture corpus
removed that excuse, but it left a second one behind: the check was bound to
that fixture. It filtered the served read to ``source_type ==
alpha_local_fixture`` and derived its expected subject from the fixture run id,
so content ingested through any other intake door — the CRM evidence provider,
an OKF drop, a governed publish — could never satisfy it. A criterion that only
its own fixture can meet is a test of the fixture, not of the answer path.

So the check is anchored on the corpus instead of on a label. There are two
corpus kinds, and they differ only in where the expected citation comes from:

* ``labelled_fixture`` — the labelled corpus written by
  ``seed_alpha_local_knowledge_fixture``. Its citation is known before the read
  (the fixture provider and the corpus subject reference), so the check compares
  the served citation against that expected pair.
* ``accepted_knowledge`` — whatever accepted knowledge the tenant holds, written
  through whichever intake door put it there. Its expected citation is the
  evidence recorded for that claim at ingestion, read back through the governed
  ``knowledge.evidence`` interface. Claims are addressed by their accepted
  revision id, which both reads already carry, so no fixture identity and no
  subject convention is involved.

Both kinds are read off the real served read path (``knowledge.resolve.v1``
through the platform-service gateway, the same interface Aria invokes with
``model_visible``). Nothing here is a raw insert or a fixture-shaped shortcut
around the product.

What that proves and what it does not prove are both carried in every receipt
as ``proves`` and ``does_not_prove``. A demonstration is more honest than an
indefinite NOT VERIFIED *only if* the limitation travels with the verdict, so
the limitation is machine-readable rather than prose a reader has to remember.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from typing import Any, Mapping, Sequence

from command_center.platform_service_gateway import (
    PlatformServiceInvocationContext,
    invoke_platform_service,
)
from organization_knowledge.fixture_corpus import (
    FIXTURE_CORPUS_KIND,
    FIXTURE_OBJECT_TYPE,
    FIXTURE_PAYLOAD_SCHEMA_VERSION,
    FIXTURE_PROVIDER_KEY,
    fixture_subject_ref,
)
from organization_knowledge.models import AcceptedKnowledgeProjection
from organization_knowledge.services import KnowledgeNotFound
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.rls import tenant_database_unit_if_unbound

#: Receipt schema for one served-citation acceptance assessment. Version 2 adds
#: the corpus kind and the recorded-citation comparison; a version 1 receipt
#: always described the labelled fixture corpus.
SERVED_CITATION_ACCEPTANCE_SCHEMA = "brain.served-citation-acceptance.v2"

#: The served interface and operation the Aria read path uses.
SERVED_RESOLVE_INTERFACE = "organization_knowledge.knowledge.resolve"
SERVED_RESOLVE_VERSION = "v1"
SERVED_RESOLVE_OPERATION = "resolve"

#: The governed interface that returns the evidence recorded for one accepted
#: claim. The expectation for an arbitrary corpus is read here, not inferred.
SERVED_EVIDENCE_INTERFACE = "organization_knowledge.knowledge.evidence"
SERVED_EVIDENCE_VERSION = "v1"
SERVED_EVIDENCE_OPERATION = "read_evidence"

#: Registry-authorized consumer for both interfaces (``command_center/registry.py``).
SERVED_RESOLVE_CONSUMER = "aria_orchestration"

#: Corpus kind for the labelled fixture written by the local seed command.
LABELLED_FIXTURE_CORPUS_KIND = FIXTURE_CORPUS_KIND

#: Corpus kind for whatever accepted knowledge the tenant holds. This is the
#: corpus an ingested record, an admitted OKF drop or a governed publish lands
#: in, so a real intake path can satisfy the criterion.
ACCEPTED_CORPUS_KIND = "accepted_knowledge"

#: How the accepted corpus names itself in a receipt.
ACCEPTED_CORPUS_LABEL = "organization accepted knowledge"

#: What a passing assessment demonstrates.
SERVED_CITATION_PROVES: tuple[str, ...] = (
    "the served knowledge read used by Aria returns an accepted claim for this question",
    "the served claim carries the citation of the record it came from: source type, source reference and observed date",
    "the served citation is the record the claim was ingested from, as recorded on the governed evidence read",
    "the read is receipted on the governed access path, so the answer path can show what it read",
)

#: What a passing assessment does NOT demonstrate. Never omitted from a receipt.
SERVED_CITATION_DOES_NOT_PROVE: tuple[str, ...] = (
    "completeness: the served read is ranked and limit-bounded, so accepted claims outside the returned window are not assessed",
    "general ingestion: nothing here shows that every ingested record or document becomes a citable claim",
    "deployed readiness: nothing here shows that a deployed build holds this content or serves it",
)

#: Fail reasons, in the order they are checked.
REASON_EMPTY_CORPUS = "empty_corpus"
REASON_CORPUS_CLAIM_NOT_SERVED = "corpus_claim_not_served"
REASON_RECORDED_EVIDENCE_MISSING = "recorded_evidence_missing"
REASON_UNCITED_CLAIM = "uncited_corpus_claim"
REASON_INCOMPLETE_CITATION = "incomplete_citation"
REASON_FOREIGN_CITATION = "citation_not_from_the_corpus"
REASON_UNLABELLED_CLAIM = "unlabelled_corpus_claim"

#: Every citation a served claim must carry to count as citing its record.
CITATION_FIELDS = ("source_type", "source_ref", "observed_at")


@dataclass(frozen=True)
class RecordedCitation:
    """One citation a corpus claim must carry: a source type and a record."""

    source_type: str
    source_ref: str


@dataclass(frozen=True)
class ExpectedClaim:
    """One claim the corpus holds, and the citations it must be served with.

    ``claim_id`` is the accepted revision id both reads carry. A labelled
    fixture does not know that id before the read, so it addresses its claim by
    ``(object_type, subject_ref)`` instead; ``citations`` is then the expected
    pair rather than a citation read back from persisted evidence.
    """

    claim_id: str
    object_type: str
    subject_ref: str
    citations: tuple[RecordedCitation, ...] = ()

    def identifies(self, claim: Mapping[str, Any]) -> bool:
        """True when ``claim`` is this expected claim."""

        if self.claim_id:
            return str(claim.get("claim_id") or "") == self.claim_id
        return (
            str(claim.get("object_type") or "") == self.object_type
            and str(claim.get("subject_ref") or "") == self.subject_ref
        )


@dataclass(frozen=True)
class ServedCitationCorpus:
    """The claims a served read is judged against, and how they are labelled."""

    kind: str
    label: str
    object_types: tuple[str, ...]
    expected_claims: tuple[ExpectedClaim, ...]
    payload_schema_version: str | None = None
    provider: str = ""
    subject_ref: str = ""
    #: True when the read is the only thing that can show this corpus exists.
    #: The labelled fixture is written by a separate seed and has no corpus
    #: query of its own, so an empty read means an empty corpus; accepted
    #: knowledge is established by the query above, so an empty read of a
    #: corpus that does exist is a corpus claim that was not served.
    claims_identified_from_read: bool = False


def fixture_citation_corpus(fixture_run_id: str) -> ServedCitationCorpus:
    """The labelled fixture corpus for one explicit fixture run.

    Fails closed on a malformed run id: ``fixture_subject_ref`` refuses rather
    than inventing a subject reference.
    """

    subject_ref = fixture_subject_ref(fixture_run_id)
    return ServedCitationCorpus(
        kind=LABELLED_FIXTURE_CORPUS_KIND,
        label=FIXTURE_PAYLOAD_SCHEMA_VERSION,
        object_types=(FIXTURE_OBJECT_TYPE,),
        expected_claims=(
            ExpectedClaim(
                claim_id="",
                object_type=FIXTURE_OBJECT_TYPE,
                subject_ref=subject_ref,
                citations=(
                    RecordedCitation(
                        source_type=FIXTURE_PROVIDER_KEY,
                        source_ref=subject_ref,
                    ),
                ),
            ),
        ),
        payload_schema_version=FIXTURE_PAYLOAD_SCHEMA_VERSION,
        provider=FIXTURE_PROVIDER_KEY,
        subject_ref=subject_ref,
        claims_identified_from_read=True,
    )


def accepted_citation_corpus(
    *,
    organization_id: Any,
    object_types: Sequence[str] = (),
    limit: int = 20,
    query: str = "",
) -> ServedCitationCorpus:
    """The accepted claims this organization holds, whichever door wrote them.

    The expected citation for each claim is filled in later, from the governed
    evidence read: this function only establishes the corpus identity, so it
    stays a single bounded, tenant-scoped query.
    """
    from .lifecycle import _ranked_recall_queryset

    # A deployed cell refuses an org-scoped statement on a connection with no
    # ``app.org_id`` bind (TENANT_ORG_READ_TRIPWIRE=refuse; tripwire ledger
    # row 286, refused 2026-10-25 on alias ``default``, txn ``autocommit``,
    # table ``organization_knowledge_acceptedknowledgeprojection``, this
    # site). ``set_current_organization_id`` only sets the Python-side
    # context; the bind is what makes the statement legal, and this corpus
    # read is the first org-scoped statement the assessment issues.
    # ``if_unbound`` keeps a caller's own matching bind, so nesting stays
    # correct.
    with tenant_database_unit_if_unbound(
        str(organization_id),
        using=current_tenant_db_alias(),
    ):
        projections = AcceptedKnowledgeProjection.all_objects.filter(
            organization_id=organization_id,
            status=AcceptedKnowledgeProjection.Status.ACTIVE,
            current_revision_id__isnull=False,
        )
        if object_types:
            projections = projections.filter(object_type__in=tuple(object_types))
        rows = []
        if str(query or "").strip():
            ranked = _ranked_recall_queryset(
                projections,
                str(query).strip(),
                deterministic_order=("object_type", "subject_ref", "id"),
            )
            rows = list(
                ranked.values_list(
                    "current_revision_id",
                    "object_type",
                    "subject_ref",
                )[: int(limit)]
            )
        if not rows:
            rows = list(
                projections.order_by("object_type", "subject_ref", "id").values_list(
                    "current_revision_id",
                    "object_type",
                    "subject_ref",
                )[: int(limit)]
            )
    return ServedCitationCorpus(
        kind=ACCEPTED_CORPUS_KIND,
        label=ACCEPTED_CORPUS_LABEL,
        object_types=tuple(dict.fromkeys(str(value) for value in object_types)),
        expected_claims=tuple(
            ExpectedClaim(
                claim_id=str(claim_id),
                object_type=str(object_type or ""),
                subject_ref=str(subject_ref or ""),
            )
            for claim_id, object_type, subject_ref in rows
        ),
    )


def _citations(claim: Mapping[str, Any]) -> list[dict[str, str]]:
    """Return every citation a served claim carries, normalized."""

    return [
        {field: str(row.get(field) or "") for field in CITATION_FIELDS}
        for row in (claim.get("evidence") or [])
        if isinstance(row, Mapping)
    ]


def _complete(citation: Mapping[str, str]) -> bool:
    """True when a citation names a source and a record, and says when."""

    return all(citation[field] for field in CITATION_FIELDS)


def _recorded_citations(
    platform_context: PlatformServiceInvocationContext,
    claim_id: str,
) -> tuple[RecordedCitation, ...] | None:
    """The citations recorded for one accepted claim, or ``None`` if there are none."""

    try:
        outcome = invoke_platform_service(
            platform_context,
            interface_identity=SERVED_EVIDENCE_INTERFACE,
            version=SERVED_EVIDENCE_VERSION,
            operation=SERVED_EVIDENCE_OPERATION,
            request={"claim_id": claim_id},
            model_visible=True,
        )
    except KnowledgeNotFound:
        return None
    return tuple(
        RecordedCitation(
            source_type=str(row.get("source_type") or ""),
            source_ref=str(row.get("source_ref") or ""),
        )
        for row in (outcome.result.get("evidence") or [])
        if isinstance(row, Mapping)
    )


def _with_recorded_citations(
    corpus: ServedCitationCorpus,
    *,
    platform_context: PlatformServiceInvocationContext,
    served_result: Mapping[str, Any],
) -> ServedCitationCorpus:
    """Attach the recorded citation of every corpus claim the read served."""

    expected_by_id = {
        expected.claim_id: expected for expected in corpus.expected_claims if expected.claim_id
    }
    recorded: dict[str, tuple[RecordedCitation, ...]] = {}
    for claim in served_result.get("claims") or []:
        if not isinstance(claim, Mapping):
            continue
        claim_id = str(claim.get("claim_id") or "")
        if claim_id not in expected_by_id or claim_id in recorded:
            continue
        rows = _recorded_citations(platform_context, claim_id)
        recorded[claim_id] = rows if rows is not None else ()
    return replace(
        corpus,
        expected_claims=tuple(
            replace(expected, citations=recorded.get(expected.claim_id, expected.citations))
            if expected.claim_id in recorded
            else expected
            for expected in corpus.expected_claims
        ),
    )


def build_served_citation_receipt(
    *,
    served_result: Mapping[str, Any],
    corpus: ServedCitationCorpus,
    query: str,
) -> dict[str, Any]:
    """Judge one served ``resolve`` result against a corpus.

    Fails closed: an empty corpus, a corpus the read did not serve, a claim with
    no recorded evidence, a claim with no citation, a citation that does not
    name its source, a citation that belongs to another record, and a claim that
    does not declare a labelled corpus's payload schema are each their own named
    failure. A pass requires every served corpus claim to carry the citation of
    the record it came from.
    """

    served_claims = [
        claim for claim in (served_result.get("claims") or []) if isinstance(claim, Mapping)
    ]
    matched: list[tuple[Mapping[str, Any], ExpectedClaim]] = []
    for claim in served_claims:
        for expected in corpus.expected_claims:
            if expected.identifies(claim):
                matched.append((claim, expected))
                break
    matched_ids = {expected.claim_id for _claim, expected in matched if expected.claim_id}

    assessed: list[dict[str, Any]] = []
    missing_recorded: list[str] = []
    uncited: list[str] = []
    incomplete: list[str] = []
    foreign: list[str] = []
    unlabelled: list[str] = []
    for claim, expected in matched:
        claim_id = str(claim.get("claim_id") or "")
        citations = _citations(claim)
        recorded = [
            {"source_type": row.source_type, "source_ref": row.source_ref}
            for row in expected.citations
        ]
        expected_pairs = {(row.source_type, row.source_ref) for row in expected.citations}
        cites_record = bool(citations) and all(
            (citation["source_type"], citation["source_ref"]) in expected_pairs
            for citation in citations
        )
        if expected.claim_id and not expected.citations:
            missing_recorded.append(claim_id)
        elif not citations:
            uncited.append(claim_id)
        elif not all(_complete(citation) for citation in citations):
            incomplete.append(claim_id)
        elif not cites_record:
            foreign.append(claim_id)
        payload = claim.get("payload")
        schema_version = (
            str(dict(payload).get("schema_version") or "")
            if isinstance(payload, Mapping)
            else ""
        )
        if corpus.payload_schema_version is not None and (
            schema_version != corpus.payload_schema_version
        ):
            unlabelled.append(claim_id)
        assessed.append(
            {
                "claim_id": claim_id,
                "projection_id": str(claim.get("projection_id") or ""),
                "object_type": str(claim.get("object_type") or ""),
                "subject_ref": str(claim.get("subject_ref") or ""),
                "payload_schema_version": schema_version,
                "citations": citations,
                "recorded_citations": recorded,
                "cites_the_record": cites_record,
            }
        )

    not_served = [
        expected.claim_id
        for expected in corpus.expected_claims
        if expected.claim_id and expected.claim_id not in matched_ids
    ]
    empty = not corpus.expected_claims or (
        corpus.claims_identified_from_read and not served_claims
    )
    if empty:
        status, reason = "fail", REASON_EMPTY_CORPUS
    elif not matched:
        status, reason = "fail", REASON_CORPUS_CLAIM_NOT_SERVED
    elif missing_recorded:
        status, reason = "fail", REASON_RECORDED_EVIDENCE_MISSING
    elif uncited:
        status, reason = "fail", REASON_UNCITED_CLAIM
    elif incomplete:
        status, reason = "fail", REASON_INCOMPLETE_CITATION
    elif foreign:
        status, reason = "fail", REASON_FOREIGN_CITATION
    elif unlabelled:
        status, reason = "fail", REASON_UNLABELLED_CLAIM
    else:
        status, reason = "pass", None

    receipt = dict(served_result.get("receipt") or {})
    return {
        "schema_version": SERVED_CITATION_ACCEPTANCE_SCHEMA,
        "status": status,
        "reason": reason,
        "corpus_kind": corpus.kind,
        "corpus_label": corpus.label,
        "corpus_object_types": list(corpus.object_types),
        "corpus_provider": corpus.provider,
        "corpus_subject_ref": corpus.subject_ref,
        "query": query,
        "expected_claim_count": len(corpus.expected_claims),
        "served_claim_count": len(matched),
        "claims": assessed,
        "recorded_evidence_missing_claim_ids": missing_recorded,
        "uncited_claim_ids": uncited,
        "incomplete_citation_claim_ids": incomplete,
        "foreign_citation_claim_ids": foreign,
        "unlabelled_claim_ids": unlabelled,
        "corpus_claim_ids_not_served": not_served,
        "access_receipt_id": str(receipt.get("receipt_id") or ""),
        "proves": list(SERVED_CITATION_PROVES),
        "does_not_prove": list(SERVED_CITATION_DOES_NOT_PROVE),
    }


def assess_served_citation(
    platform_context: PlatformServiceInvocationContext,
    *,
    query: str,
    fixture_run_id: str = "",
    object_types: Sequence[str] = (),
    limit: int = 20,
) -> dict[str, Any]:
    """Read the served resolve interface and assess the corpus it answers from.

    With ``fixture_run_id`` the corpus is the labelled fixture; without it the
    corpus is the organization's accepted knowledge, whatever intake door wrote
    it. The read goes through the platform-service gateway with
    ``model_visible=True``, so it exercises the same interface, version,
    authorization and result schema Aria uses, not a direct service call.

    Every assessment mints its own read identity. The read path replays a
    receipt by ``(request id, operation, request hash)``, so reusing a caller's
    request id would hand back the corpus as it looked on an earlier run — a
    stale pass, which is the one result this check must never produce.
    """

    corpus = (
        fixture_citation_corpus(fixture_run_id)
        if fixture_run_id
        else accepted_citation_corpus(
            organization_id=platform_context.organization.id,
            object_types=object_types,
            limit=limit,
            query=query,
        )
    )
    assessment_context = replace(platform_context, request_id=str(uuid.uuid4()))
    outcome = invoke_platform_service(
        assessment_context,
        interface_identity=SERVED_RESOLVE_INTERFACE,
        version=SERVED_RESOLVE_VERSION,
        operation=SERVED_RESOLVE_OPERATION,
        request={
            "query": query,
            "object_types": list(corpus.object_types),
            "limit": int(limit),
        },
        model_visible=True,
    )
    served_result = outcome.result
    if corpus.kind == ACCEPTED_CORPUS_KIND:
        corpus = _with_recorded_citations(
            corpus,
            platform_context=assessment_context,
            served_result=served_result,
        )
    return build_served_citation_receipt(
        served_result=served_result,
        corpus=corpus,
        query=query,
    )
