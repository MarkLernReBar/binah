"""The citation an assistant answer may print, and the parser that reads it back.

Extracted from Aria's answer shaping (``ai_agents/aria_brain_followups.py`` and
the ``_accepted_citation`` helpers around it). Two rules survive the extraction
unchanged, and both are load-bearing:

* A citation names an ACCEPTED page and its stable id. A proposal, a candidate or
  a draft is never citable, because an answer that cites an unaccepted page
  teaches the operator that the page is knowledge.
* The citation carries the page id in its path, so the next turn can read the
  exact page again BY ID instead of searching for it again. The source learned
  this the expensive way: a follow-up search that missed made Aria retract a
  sourced answer.

The path is this product's Knowledge route (``/knowledge``), not the source's
Command Center route, and the parser is built from the same shape so an answer
this surface produced is the answer this surface can read back.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

from organization_knowledge.current_evidence import ClaimEvidence, current_claims

#: The page route this product serves. Kept in one place because the citation
#: text, the parser and the UI all have to agree on it.
KNOWLEDGE_PATH = "/knowledge"
CITATION_QUERY_PARAM = "page"
BRAIN_REF_PREFIX = "brain:"
#: The only authority a citation may claim. Nothing else is citable.
ACCEPTED_CITATION_LABEL = "accepted"

#: Characters of a claim quoted into a citation row's snippet.
SNIPPET_CHARS = 240


def page_path(page_id: str) -> str:
    """The route that opens one accepted page by id."""

    return f"{KNOWLEDGE_PATH}?{CITATION_QUERY_PARAM}={BRAIN_REF_PREFIX}{str(page_id).strip()}"


@dataclass(frozen=True)
class AssistantCitation:
    """One citable page: its identity, its words, and where the operator can open it."""

    ref: str
    page_id: str
    slug: str
    title: str
    page_type: str
    path: str
    snippet: str
    as_of: str
    stale: bool
    owner: str
    claim_ids: tuple[str, ...]
    source_refs: tuple[str, ...]
    facts: tuple[ClaimEvidence, ...] = ()

    @property
    def citation(self) -> str:
        """The citation as an answer prints it: one link, one authority label."""

        title = " ".join(str(self.title or "").replace("[", "").replace("]", "").split())
        return f"[{ACCEPTED_CITATION_LABEL}: {title}]({self.path})"

    def as_payload(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "page_id": self.page_id,
            "slug": self.slug,
            "title": self.title,
            "page_type": self.page_type,
            "path": self.path,
            "snippet": self.snippet,
            "as_of": self.as_of,
            "stale": self.stale,
            "owner": self.owner,
            "claim_ids": list(self.claim_ids),
            "source_refs": list(self.source_refs),
            "citation": self.citation,
            "authority": ACCEPTED_CITATION_LABEL,
            "evidence_kind": "claim" if self.facts else "document",
            "facts": [fact.as_payload() for fact in self.facts],
        }


def _clip(text: str, limit: int) -> str:
    """Clip prose to *limit* characters at a word boundary, appending an ellipsis."""

    body = " ".join(str(text or "").split())
    if len(body) <= limit:
        return body
    clipped = body[:limit]
    last_space = clipped.rfind(" ")
    if last_space > limit * 0.5:
        clipped = clipped[:last_space]
    return clipped.rstrip(" ,;:.") + "\u2026"


def citation_for_page(row: Mapping[str, Any]) -> AssistantCitation:
    """Turn one accepted-page read row into the citation an answer may print.

    The row is ``organization_knowledge.brain_reads``' page row: accepted pages
    only, after visibility and access-grant doors. This function adds nothing to
    what that read decided; it only chooses which of the row's words a snippet
    quotes and which ids the follow-up path can use.
    """

    page_id = str(row.get("id") or "").strip()
    facts = current_claims(row)
    return AssistantCitation(
        ref=f"{BRAIN_REF_PREFIX}{page_id}" if page_id else "",
        page_id=page_id,
        slug=str(row.get("slug") or ""),
        title=str(row.get("title") or ""),
        page_type=str(row.get("page_type") or ""),
        path=page_path(page_id) if page_id else "",
        snippet=_clip(facts[0].text, SNIPPET_CHARS) if facts else "",
        as_of=str(row.get("as_of") or ""),
        stale=bool(row.get("stale", False)),
        owner=str(row.get("owner") or ""),
        claim_ids=tuple(fact.id for fact in facts),
        source_refs=tuple(dict.fromkeys(fact.source_ref for fact in facts)),
        facts=facts,
    )


def citations_for_rows(rows: Sequence[Mapping[str, Any]]) -> list[AssistantCitation]:
    """One citation per accepted page row, in the read's order, each page once."""

    found: list[AssistantCitation] = []
    seen: set[str] = set()
    for row in rows:
        citation = citation_for_page(row)
        if not citation.page_id or citation.page_id in seen:
            continue
        seen.add(citation.page_id)
        found.append(citation)
    return found


#: The one shape a citation is written in. The optional authority label in front
#: of the title is accepted so an answer that words it differently still parses;
#: the path is not optional, because the id lives there.
_CITED_PAGE_RE = re.compile(
    r"\[(?:[a-z ]{3,20}:\s*)?([^\]]{2,160})\]\(("
    + re.escape(KNOWLEDGE_PATH)
    + r"\?"
    + CITATION_QUERY_PARAM
    + r"=([^)\s]+))\)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CitedPage:
    """One page a previous answer cited, as read back out of the answer's text."""

    title: str
    path: str
    ref: str  # "brain:<id>" for an accepted native page

    @property
    def page_id(self) -> str:
        return self.ref.split(":", 1)[1] if self.ref.startswith(BRAIN_REF_PREFIX) else ""

    @property
    def citation(self) -> str:
        title = " ".join(str(self.title or "").replace("[", "").replace("]", "").split())
        return f"[{ACCEPTED_CITATION_LABEL}: {title}]({self.path})"


def cited_pages(answer: object) -> list[CitedPage]:
    """The pages one answer cited, in the order printed, once each."""

    found: list[CitedPage] = []
    seen: set[str] = set()
    for title, path, raw_id in _CITED_PAGE_RE.findall(str(answer or "")):
        page_id = unquote(raw_id).removeprefix(BRAIN_REF_PREFIX)
        key = f"{BRAIN_REF_PREFIX}{page_id}"
        if key in seen:
            continue
        seen.add(key)
        found.append(CitedPage(" ".join(title.split()), path, key))
    return found


def citation_lines(citations: Sequence[AssistantCitation]) -> list[str]:
    """The citation block an answer prints: one line per page, each citable on its own."""

    return [citation.citation for citation in citations]


__all__ = [
    "ACCEPTED_CITATION_LABEL",
    "BRAIN_REF_PREFIX",
    "CITATION_QUERY_PARAM",
    "KNOWLEDGE_PATH",
    "SNIPPET_CHARS",
    "AssistantCitation",
    "CitedPage",
    "citation_for_page",
    "citation_lines",
    "citations_for_rows",
    "cited_pages",
    "page_path",
]
