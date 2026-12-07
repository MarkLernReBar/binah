"""The optional finder: judged entry points into the Brain, on this surface's terms.

Ported from ``ai_agents/brain_finder_tool.py``, keeping the trust boundary that
file draws and dropping the Deep Agent half:

* **The caller supplies a question and nothing else.** The organization, the
  reader, the access grants and the Context Profile lens come from an
  :class:`~knowledge_assistant.scope.AssistantScope`; there is no parameter on
  this module that a payload can reach.
* **Native pages are searched only when the lens admits them.** ``include_native``
  is ``scope.lens_admitted``, computed by the same refusal the source's Co-pilot
  read uses, and the refusal is carried back in the payload instead of being
  swallowed. A restrictive or missing lens narrows the search; it never widens.
* **One conversation spends one search allowance** across both routes. The
  caller passes the allowance it counted from receipts, so a finder call cannot
  be a way around an exhausted search.
* **The judge orders pages this module supplied.** It is the source's finder
  (``organization_knowledge.brain_finder``), which verifies every candidate
  through the catalog doors before the judge sees it and returns recall order,
  labelled ``unjudged`` with its reason, when the judge does not answer. The
  judge client is injectable so a test can prove the product path without a paid
  call; when it is not injected the platform client is used, and with no key
  configured that client answers ``unconfigured`` without a request.
* **A native page is read again by its stable address before it is cited.** The
  finder's own verification happened earlier in the same call; the citation is
  produced from a second read through the accepted-page door, so a page that
  stopped being readable between the two is reported as unreadable rather than
  cited from a stale entry.

What this module does NOT claim: a non-native entry point (an article, playbook,
entity or motion brief) has no accepted-page-by-id door on this surface, so it is
returned as a named entry point with its reader address and metadata and is
explicitly marked as not re-read. Only a native page gets a citation line.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from organization_knowledge.current_evidence import readable_pages
from organization_knowledge.services import KnowledgeServiceError

from .budget import SearchAllowance
from .citations import AssistantCitation, citation_for_page, page_path
from .retrieval import (
    DOES_NOT_PROVE_COVERAGE,
    SearchAllowanceExhausted,
    page_for_citation,
    validate_question,
)
from .scope import ASSISTANT_FINDER_PURPOSE, AssistantScope

#: The tool name the source mounts, and the operation this route records.
FINDER_TOOL = "find_in_brain"
FINDER_OPERATION = "find_in_brain"

#: Entry points one call returns. The source's finder caps itself at 8
#: (``FINDER_MAX_ENTRIES``) and tells the model to read the top 1 to 3; this
#: surface's default is the citation count an operator reads at once, and every
#: native entry costs one page read.
DEFAULT_ENTRY_LIMIT = 5
MAX_ENTRY_LIMIT = 8
# An explicit search has a longer deadline than a tool call inside a chat turn.
FINDER_REQUEST_SECONDS = 12.0

#: How an entry was covered. ``accepted_page_read`` is the only state in which a
#: page may be cited.
REREAD_ACCEPTED_PAGE = "accepted_page_read"
REREAD_NOT_REREAD = "not_reread"

#: Why a non-native entry point carries no citation. Stated, not implied: the
#: address it names is real and openable, but it is not a page this surface read
#: again through the accepted-page door.
NOT_REREAD_NON_NATIVE = (
    "not re-read here: this surface re-reads accepted Brain pages by id, and a "
    "{kind} entry point is named by its catalog subject key"
)
NOT_REREAD_REFUSED = "the accepted-page read refused this page after the finder named it"
NOT_REREAD_NO_ADDRESS = "the finder returned an entry with no readable subject key"

PROVES_JUDGED = (
    "every entry the judge saw was verified by the finder's own catalog verifier for "
    "this reader before the judge ordered it"
)
PROVES_REREAD = (
    "every cited page was read again by id through the accepted-page door before it was cited"
)
PROVES_LENS = "native pages were searched only because this reader's Context Profile lens admits them"
PROVES_LENS_REFUSED = (
    "native pages were not searched, because this reader's Context Profile lens does not admit them"
)
DOES_NOT_PROVE_JUDGE = (
    "the judge's score is an ordering of pages worth opening, not an assessment of whether the "
    "page's claim is true"
)
DOES_NOT_PROVE_ENTRY = (
    "a non-native entry point was verified by the finder, not re-read by this surface, and it "
    "carries no citation line"
)
DOES_NOT_PROVE_PROSE = "this read names entry points; it does not write an answer from them"


@dataclass(frozen=True)
class FinderEntryPoint:
    """One page the finder named, and exactly how far this surface went on it."""

    subject_key: str
    kind: str
    title: str
    address: str
    reader_path: str
    mount_path: str
    score: float | None
    why_snippet: str
    epistemic_status: str
    canonical_question: str
    distilled_answer: str
    agent_rule: str
    purpose: str
    state_key: str
    conflicts: tuple[str, ...]
    connected_facts: tuple[dict[str, str], ...]
    importance_weight: float | None
    shortcut_route: str
    provenance: dict[str, Any] | None
    citation: AssistantCitation | None
    reread: str
    not_cited_reason: str

    @property
    def page_id(self) -> str:
        return self.citation.page_id if self.citation is not None else ""

    def as_payload(self) -> dict[str, Any]:
        return {
            "subject_key": self.subject_key,
            "kind": self.kind,
            "title": self.title,
            "address": self.address,
            "reader_path": self.reader_path,
            "mount_path": self.mount_path,
            "score": self.score,
            "why_snippet": self.why_snippet,
            "epistemic_status": self.epistemic_status,
            "canonical_question": self.canonical_question,
            "distilled_answer": self.distilled_answer,
            "agent_rule": self.agent_rule,
            "purpose": self.purpose,
            "state_key": self.state_key,
            "conflicts": list(self.conflicts),
            "connected_facts": [dict(fact) for fact in self.connected_facts],
            "importance_weight": self.importance_weight,
            "shortcut_route": self.shortcut_route,
            "provenance": dict(self.provenance) if self.provenance else None,
            "citation": self.citation.as_payload() if self.citation is not None else None,
            "reread": self.reread,
            "not_cited_reason": self.not_cited_reason,
        }


@dataclass(frozen=True)
class FinderReading:
    """One governed finder call: what it named, what may be cited, and what it proves."""

    status: str
    match: str
    entries: tuple[FinderEntryPoint, ...] = ()
    citations: tuple[AssistantCitation, ...] = ()
    judge: Mapping[str, Any] = field(default_factory=dict)
    recall: Mapping[str, Any] = field(default_factory=dict)
    guidance: str = ""
    native_pages_refusal: str = ""
    query_route: str = ""
    broad_summary: Mapping[str, Any] | None = None
    latency_ms: int = 0
    allowance: SearchAllowance | None = None
    proves: tuple[str, ...] = field(default_factory=tuple)
    does_not_prove: tuple[str, ...] = field(default_factory=tuple)

    @property
    def page_ids(self) -> tuple[str, ...]:
        return tuple(citation.page_id for citation in self.citations)

    @property
    def unjudged(self) -> bool:
        return str(self.judge.get("status") or "") == "unjudged"

    @property
    def stopped(self) -> str:
        return str(self.recall.get("stopped") or "")

    def as_payload(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "match": self.match,
            "citations": [citation.as_payload() for citation in self.citations],
            "citation_lines": [citation.citation for citation in self.citations if citation.facts],
            "entries": [entry.as_payload() for entry in self.entries],
            "judge": dict(self.judge),
            "recall": dict(self.recall),
            "guidance": self.guidance,
            "native_pages": self.native_pages_refusal,
            "query_route": self.query_route,
            "broad_summary": dict(self.broad_summary) if self.broad_summary else None,
            "latency_ms": self.latency_ms,
            "allowance": self.allowance.as_payload() if self.allowance else None,
            "proves": list(self.proves),
            "does_not_prove": list(self.does_not_prove),
        }


def _provenance_payload(value: object) -> dict[str, Any] | None:
    """The finder's provenance binding as plain JSON, or None when it has none."""

    if value is None:
        return None
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            payload = dump(mode="json")
        except TypeError:  # pragma: no cover - a non-pydantic binding
            payload = dump()
        return dict(payload) if isinstance(payload, Mapping) else None
    return dict(value) if isinstance(value, Mapping) else None


def reader_path_for(subject_key: str) -> str:
    """The reader route for one subject key.

    A native key keeps the product's canonical citation route
    (``/knowledge?page=brain:<id>``, ``citations.page_path``). Any other subject
    keeps its own catalog key, encoded, because the reader opens a subject by key
    and this surface must not invent an id for a page it did not read.
    """

    key = str(subject_key or "").strip()
    if not key:
        return ""
    if key.startswith("brain:"):
        return page_path(key.split(":", 1)[1])
    return f"/knowledge?page={quote(key, safe='')}"


def _entry(
    entry: Any,
    *,
    scope: AssistantScope,
    request_id: str,
) -> FinderEntryPoint:
    """Coverage of one finder entry: re-read a native page, describe anything else."""

    subject_key = str(getattr(entry, "subject_key", "") or "").strip()
    kind = str(getattr(entry, "kind", "") or "").strip()
    citation: AssistantCitation | None = None
    reread = REREAD_NOT_REREAD
    not_cited = ""
    if kind == "native":
        page_id = subject_key.split(":", 1)[1] if subject_key.startswith("brain:") else ""
        if not page_id:
            not_cited = NOT_REREAD_NO_ADDRESS
        else:
            try:
                page = page_for_citation(scope=scope, page_id=page_id, request_id=request_id)
            except KnowledgeServiceError:
                # The finder verified it moments ago; the door refuses it now. A
                # stale entry is not a citation.
                not_cited = NOT_REREAD_REFUSED
            else:
                citation = citation_for_page(dict(page))
                reread = REREAD_ACCEPTED_PAGE
    elif subject_key:
        not_cited = NOT_REREAD_NON_NATIVE.format(kind=kind or "non-native")
    else:
        not_cited = NOT_REREAD_NO_ADDRESS

    conflicts = getattr(entry, "conflicts", ()) or ()
    connected = getattr(entry, "connected_facts", ()) or ()
    if citation is not None:
        # Catalog link summaries are page bodies. Resolve the linked page under the
        # current reader and quote only its sourced claims. Never forward cached prose.
        targets = [fact for fact in connected if isinstance(fact, Mapping) and fact.get("target_slug")]
        context = scope.context(purpose=ASSISTANT_FINDER_PURPOSE, request_id=request_id)
        by_slug = {row["slug"]: citation_for_page(row) for row in
                   readable_pages(context, (fact["target_slug"] for fact in targets))}
        connected = [
            {"predicate": str(fact.get("predicate") or "references"), "target_slug": target.slug,
             "target_title": target.title, "summary": target.snippet}
            for fact in targets if (target := by_slug.get(fact["target_slug"])) is not None
        ]
        conflicts = [
            f"Contested by {fact['target_title']} ({fact['target_slug']})"
            for fact in connected if fact["predicate"] == "conflicts_with"
        ]

    return FinderEntryPoint(
        subject_key=subject_key,
        kind=kind,
        title=citation.title if citation else str(getattr(entry, "title", "") or ""),
        address=subject_key,
        reader_path=reader_path_for(subject_key),
        # The mount path names a file in the source's agent filesystem. This
        # surface does not mount that filesystem, so the path is reported as the
        # finder supplied it and never presented as a link to open here.
        mount_path=str(getattr(entry, "path", "") or ""),
        score=getattr(entry, "score", None),
        why_snippet=citation.snippet if citation else str(getattr(entry, "why_snippet", "") or ""),
        epistemic_status=str(getattr(entry, "epistemic_status", "") or ""),
        canonical_question=str(page.get("canonical_question") or "") if citation else str(getattr(entry, "canonical_question", "") or ""),
        distilled_answer=citation.snippet if citation else str(getattr(entry, "distilled_answer", "") or ""),
        agent_rule=str(getattr(entry, "agent_rule", "") or ""),
        purpose=str(getattr(entry, "purpose", "") or ""),
        state_key=str(getattr(entry, "state_key", "") or ""),
        conflicts=tuple(str(item) for item in conflicts),
        connected_facts=tuple(
            {str(key): str(value) for key, value in dict(fact).items()}
            for fact in connected
            if isinstance(fact, Mapping)
        ),
        importance_weight=getattr(entry, "importance_weight", None),
        shortcut_route=str(getattr(entry, "shortcut_route", "") or ""),
        provenance=_provenance_payload(getattr(entry, "provenance", None)),
        citation=citation,
        reread=reread,
        not_cited_reason=not_cited,
    )


def _judge_payload(judge: Any) -> dict[str, Any]:
    """The judge's own state, including the reason it did not answer."""

    status = str(getattr(judge, "status", "") or "")
    return {
        "status": status,
        "skip_reason": str(getattr(judge, "skip_reason", "") or ""),
        "judged": status == "judged",
        "unjudged": status == "unjudged",
        "model": getattr(judge, "model", None),
        "candidates": int(getattr(judge, "candidates", 0) or 0),
        "latency_ms": int(getattr(judge, "latency_ms", 0) or 0),
    }


def _recall_payload(recall: Any) -> dict[str, Any]:
    """What recall covered, and why it stopped if it did."""

    stopped = getattr(recall, "stopped", None)
    return {
        "matched": int(getattr(recall, "matched", 0) or 0),
        "authorized": int(getattr(recall, "authorized", 0) or 0),
        "word_ranked": int(getattr(recall, "word_ranked", 0) or 0),
        "complete": bool(getattr(recall, "complete", False)),
        "stopped": str(stopped) if stopped else "",
        "leg_ms": int(getattr(recall, "leg_ms", 0) or 0),
        "latency_ms": int(getattr(recall, "latency_ms", 0) or 0),
    }


def find_entries(
    *,
    scope: AssistantScope,
    question: str,
    request_id: str,
    allowance: SearchAllowance,
    client: Any = None,
    limit: int = DEFAULT_ENTRY_LIMIT,
) -> FinderReading:
    """Run one governed finder call for this reader and this conversation.

    ``client`` is the platform judgment client by default. It is a keyword
    argument only, never a payload field, and a test may inject a deterministic
    judge to prove the product path without a paid call.
    """

    if not allowance.allowed:
        raise SearchAllowanceExhausted(allowance)
    body = validate_question(question)
    bounded = max(1, min(int(limit), MAX_ENTRY_LIMIT))
    context = scope.context(
        purpose=ASSISTANT_FINDER_PURPOSE,
        request_id=f"{request_id}:find",
    )
    started = time.monotonic()
    include_native = scope.lens_admitted

    from organization_knowledge.brain_finder import find_in_brain

    # The source wraps the call in its trusted organization scope, so the read
    # leg is bound and the judge, which runs on a pool thread, carries none.
    from tenancy.context import organization_scope

    with organization_scope(organization_id=str(scope.organization_id)):
        result = find_in_brain(
            context,
            question=body,
            include_native=include_native,
            client=client,
            semantic_fallback=True,
            current_evidence=True,
            deadline=started + FINDER_REQUEST_SECONDS,
        )

    entries = tuple(
        point for entry in result.entries
        if (point := _entry(entry, scope=scope, request_id=request_id)).reader_path
        and (point.kind != "native" or point.citation is not None)
    )
    entries = tuple(sorted(entries, key=lambda point: bool(point.citation and not point.citation.facts))[:bounded])
    citations = tuple(entry.citation for entry in entries if entry.citation is not None)
    judge = _judge_payload(result.judge)
    recall = _recall_payload(result.recall)
    refusal = "" if include_native else (scope.lens_refusal or "")
    if any(citation.facts for citation in citations):
        status = "grounded"
    elif entries:
        status = "entry_points"
    else:
        status = "empty"
    proves: list[str] = []
    if include_native:
        proves.append(PROVES_LENS)
    else:
        proves.append(PROVES_LENS_REFUSED)
    if entries and judge.get("status") == "judged":
        proves.append(PROVES_JUDGED)
    if citations:
        proves.append(PROVES_REREAD)
    return FinderReading(
        status=status,
        match=str(result.match),
        entries=entries,
        citations=citations,
        judge=judge,
        recall=recall,
        guidance=str(result.guidance or ""),
        native_pages_refusal=refusal,
        query_route=str(getattr(result, "query_route", "") or ""),
        broad_summary=getattr(result, "broad_summary", None),
        latency_ms=max(0, int((time.monotonic() - started) * 1000)),
        allowance=allowance,
        proves=tuple(proves),
        does_not_prove=(DOES_NOT_PROVE_JUDGE, DOES_NOT_PROVE_ENTRY, DOES_NOT_PROVE_COVERAGE, DOES_NOT_PROVE_PROSE),
    )


__all__ = [
    "DEFAULT_ENTRY_LIMIT",
    "DOES_NOT_PROVE_ENTRY",
    "DOES_NOT_PROVE_JUDGE",
    "DOES_NOT_PROVE_PROSE",
    "FINDER_OPERATION",
    "FINDER_TOOL",
    "MAX_ENTRY_LIMIT",
    "NOT_REREAD_NON_NATIVE",
    "NOT_REREAD_NO_ADDRESS",
    "NOT_REREAD_REFUSED",
    "PROVES_JUDGED",
    "PROVES_LENS",
    "PROVES_LENS_REFUSED",
    "PROVES_REREAD",
    "REREAD_ACCEPTED_PAGE",
    "REREAD_NOT_REREAD",
    "FinderEntryPoint",
    "FinderReading",
    "find_entries",
    "reader_path_for",
]
