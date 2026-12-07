"""Source-bearing assertions from an authorized, current accepted-page read."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ClaimEvidence:
    id: str
    text: str
    source_ref: str

    def as_payload(self) -> dict[str, str]:
        return {"id": self.id, "text": self.text, "source_ref": self.source_ref}


def current_claims(row: Mapping[str, Any]) -> tuple[ClaimEvidence, ...]:
    """The accepted-page read has already applied lifecycle and reader permissions."""
    found = []
    for claim in row.get("claims") or ():
        if isinstance(claim, Mapping):
            values = [claim.get(key) for key in ("id", "text", "source_ref")]
            if all(isinstance(value, str) and value.strip() for value in values):
                found.append(ClaimEvidence(*(value.strip() for value in values)))
    return tuple(found)


def readable_pages(context, slugs):
    """Batch the common path; an inaccessible neighbour never hides other readable pages."""
    from .brain_reads import read_accepted_page, read_accepted_pages
    from .services import KnowledgeAuthorizationError, KnowledgeNotFound

    slugs = list(dict.fromkeys(slugs))
    if not slugs:
        return []
    try:
        return read_accepted_pages(context, slugs=slugs)
    except (KnowledgeAuthorizationError, KnowledgeNotFound):
        rows = []
        for slug in slugs:
            try:
                rows.append(read_accepted_page(context, slug=slug))
            except (KnowledgeAuthorizationError, KnowledgeNotFound):
                continue
        return rows
