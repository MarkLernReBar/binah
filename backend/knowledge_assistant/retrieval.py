"""Grounded retrieval: what the assistant may read, in what order, and what it may cite.

The shape is the source's agentic Brain read (ADR 0007), without the model:

1. **Entry points.** ``organization_knowledge.brain_reads.search_accepted`` finds
   the accepted pages that answer the question. That read is accepted-only, and
   every page passes the Brain visibility door and the reader's access grants
   before it is returned.
2. **Pages.** The best entry points are then read BY ID through
   ``read_accepted_page_by_id`` — the same door a follow-up uses. So the page a
   query cites and the page a follow-up re-reads are the same page read the same
   way, and a citation can be re-read later without searching again.
3. **No model.** This app does not generate prose. It returns the accepted
   evidence, the citation for each page, and the receipt that says what the read
   proved. An answer written from it is the calling surface's business.

Two honesty rules are enforced here rather than left to a caller:

* A read that found nothing recorded says so, and says whether the search was
  bounded (it stopped at its scan cap with candidates unread). A bounded scan
  that found nothing is not "the Brain has nothing".
* A page that fails the read door between the search and the page read is
  dropped from the citations, never cited from a stale row.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from organization_knowledge.brain_reads import search_accepted
from organization_knowledge.services import KnowledgeNotFound, KnowledgeServiceError

from .budget import SearchAllowance
from .citations import AssistantCitation, citation_for_page
from .scope import ASSISTANT_READ_PURPOSE, MAX_QUESTION_CHARS, AssistantScope

#: Pages one query cites. The source's finder returns at most 8 entry points and
#: tells the model to read the top 1 to 3; a citation list an operator can read
#: is shorter than either, and every entry here costs one page read.
DEFAULT_CITATION_LIMIT = 5
MAX_CITATION_LIMIT = 8

#: What an answer says when the Brain holds nothing that matches.
EMPTY_CONTENT = "Not recorded in the Company Brain."

SEARCH_ALLOWANCE_EXHAUSTED = "search_budget_exhausted"

PROVES_GROUNDED = "every cited page was read through the accepted-page door for this reader"
PROVES_ACCEPTED_ONLY = "only accepted pages and their accepted claims were returned"
DOES_NOT_PROVE_SEMANTIC = (
    "matching is by the page's words, stems and close misspellings, not by meaning"
)
DOES_NOT_PROVE_COVERAGE = (
    "a page the reader may not see, or a proposal not yet accepted, is invisible to this read"
)
DOES_NOT_PROVE_PROSE = "this read returns evidence; it does not write an answer from it"


def question_hash(question: str) -> str:
    """A stable digest of the question, so two turns can be compared without storing it."""

    return hashlib.sha256(" ".join(str(question or "").split()).casefold().encode()).hexdigest()


@dataclass(frozen=True)
class GroundedAnswer:
    """One grounded read: citable pages, the allowance it spent, and what it proves."""

    status: str
    citations: tuple[AssistantCitation, ...] = ()
    allowance: SearchAllowance | None = None
    scan_bounded: bool = False
    lens_refusal: str | None = None
    latency_ms: int = 0
    empty_content: str = ""
    proves: tuple[str, ...] = field(default_factory=tuple)
    does_not_prove: tuple[str, ...] = field(default_factory=tuple)

    @property
    def page_ids(self) -> tuple[str, ...]:
        return tuple(citation.page_id for citation in self.citations)

    @property
    def claim_ids(self) -> tuple[str, ...]:
        found: list[str] = []
        for citation in self.citations:
            found.extend(citation.claim_ids)
        return tuple(found)

    def as_payload(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "citations": [citation.as_payload() for citation in self.citations],
            "citation_lines": [citation.citation for citation in self.citations if citation.facts],
            "empty_content": self.empty_content,
            "scan_bounded": self.scan_bounded,
            "lens_refusal": self.lens_refusal,
            "latency_ms": self.latency_ms,
            "allowance": self.allowance.as_payload() if self.allowance else None,
            "proves": list(self.proves),
            "does_not_prove": list(self.does_not_prove),
        }


class SearchAllowanceExhausted(KnowledgeServiceError):
    """The conversation has spent its searches; the refusal names the allowance."""

    code = SEARCH_ALLOWANCE_EXHAUSTED

    def __init__(self, allowance: SearchAllowance) -> None:
        super().__init__(
            f"This conversation has used all {allowance.limit} Knowledge searches. "
            "Answer from the pages already found, or start a new conversation."
        )
        self.allowance = allowance


def validate_question(question: object) -> str:
    """The question, trimmed, or a typed refusal naming the limit it broke."""

    body = " ".join(str(question or "").split())
    if not body:
        raise KnowledgeServiceError("a question is required")
    if len(body) > MAX_QUESTION_CHARS:
        raise KnowledgeServiceError(
            f"the question exceeds the {MAX_QUESTION_CHARS}-character limit"
        )
    return body


def _read_page(scope: AssistantScope, page_id: str, *, request_id: str):
    """Read exactly one accepted page by id through the canonical read door."""

    from organization_knowledge.brain_reads import read_accepted_page_by_id

    context = scope.context(
        purpose=ASSISTANT_READ_PURPOSE,
        request_id=f"{request_id}:page:{page_id}",
    )
    return read_accepted_page_by_id(context, page_id=page_id)


def answer_question(
    *,
    scope: AssistantScope,
    question: str,
    request_id: str,
    allowance: SearchAllowance,
    limit: int = DEFAULT_CITATION_LIMIT,
) -> GroundedAnswer:
    """Read the accepted pages that answer ``question`` and return their citations.

    ``allowance`` is spent by the caller's receipt count before this call, so this
    function refuses rather than reading when no search is left: the budget is
    enforced where the number is known, not re-derived here.
    """

    if not allowance.allowed:
        raise SearchAllowanceExhausted(allowance)
    body = validate_question(question)
    bounded_limit = max(1, min(int(limit), MAX_CITATION_LIMIT))
    context = scope.context(
        purpose=ASSISTANT_READ_PURPOSE,
        request_id=f"{request_id}:search",
    )
    started = time.monotonic()
    rows = search_accepted(context, query=body, limit=MAX_CITATION_LIMIT)
    scan_bounded = bool(getattr(rows, "scan_bounded", False))

    citations: list[AssistantCitation] = []
    documents: list[AssistantCitation] = []
    seen: set[str] = set()
    for row in rows:
        page_id = str(row.get("id") or "").strip()
        if not page_id or page_id in seen:
            continue
        seen.add(page_id)
        try:
            page = _read_page(scope, page_id, request_id=request_id)
        except (KnowledgeNotFound, KnowledgeServiceError):
            # Between the search and the read, the page stopped being readable for
            # this reader (a visibility change, a retraction). A stale search row is
            # not a citation; drop it and keep the rest.
            continue
        citation = citation_for_page(page)
        if citation.facts:
            citations.append(citation)
        else:
            documents.append(citation)
        if len(citations) >= bounded_limit:
            break

    status = "grounded" if citations else "entry_points" if documents else "empty"
    citations.extend(documents[:bounded_limit - len(citations)])
    empty_content = ""
    if status == "entry_points":
        empty_content = "Matching documents are available. They have no current sourced claims."
    elif not citations:
        empty_content = (
            EMPTY_CONTENT
            if not scan_bounded
            else (
                "The search stopped at its scan cap before reading every candidate, so "
                "this is not proof that the Brain holds nothing. Search again with other "
                "words."
            )
        )
    return GroundedAnswer(
        status=status,
        citations=tuple(citations),
        allowance=allowance,
        scan_bounded=scan_bounded,
        lens_refusal=scope.lens_refusal,
        latency_ms=max(0, int((time.monotonic() - started) * 1000)),
        empty_content=empty_content,
        proves=(PROVES_GROUNDED, PROVES_ACCEPTED_ONLY) if status == "grounded" else (PROVES_ACCEPTED_ONLY,),
        does_not_prove=(DOES_NOT_PROVE_SEMANTIC, DOES_NOT_PROVE_COVERAGE, DOES_NOT_PROVE_PROSE),
    )


def page_for_citation(
    *,
    scope: AssistantScope,
    page_id: str,
    request_id: str,
) -> Mapping[str, object]:
    """One accepted page by id, as the follow-up path reads it."""

    return _read_page(scope, page_id, request_id=request_id)


__all__ = [
    "DEFAULT_CITATION_LIMIT",
    "DOES_NOT_PROVE_COVERAGE",
    "DOES_NOT_PROVE_PROSE",
    "DOES_NOT_PROVE_SEMANTIC",
    "EMPTY_CONTENT",
    "MAX_CITATION_LIMIT",
    "PROVES_ACCEPTED_ONLY",
    "PROVES_GROUNDED",
    "SEARCH_ALLOWANCE_EXHAUSTED",
    "GroundedAnswer",
    "SearchAllowanceExhausted",
    "answer_question",
    "page_for_citation",
    "question_hash",
    "validate_question",
]
