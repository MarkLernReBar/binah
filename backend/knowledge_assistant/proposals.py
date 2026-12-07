"""Shared knowledge a conversation proposes, which a person must accept.

Ported from ``ai_agents/brain_copilot_tools.py::build_propose_brain_knowledge_tool``.
The boundaries are the source's, and each one exists because the opposite
behaviour wrote knowledge nobody agreed to:

* A proposal is created through ``organization_knowledge.brain_review.propose_page``
  and is therefore ``proposed``. There is no path from this module to an accepted
  page: acceptance is a review decision a person makes.
* One conversation may propose at most ``MAX_PROPOSALS_PER_CONVERSATION`` times.
  A model that keeps "helpfully" filing proposals is stopped by the server.
* Something that reads like a personal formatting preference is refused with the
  reason, because a shared Brain page is the wrong place for it. The classifier
  is the product's own suggestion engine, not a second guess.
* The page type is chosen from the Brain's catalog, and the folder/category comes
  from the same suggestion, so a proposal lands where an administrator expects
  to find it.

What is deliberately NOT here: saving a personal preference. That tool writes to
the actor-isolated notepad and to ``sequences.UserPreference``; neither store is
part of this extraction (this app is the Knowledge boundary, and a personal
preference is not knowledge). The refusal below names that difference so the
calling surface can offer the right tool.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from django.utils import timezone

from organization_knowledge.services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeRequestContext,
    KnowledgeServiceError,
)

from .budget import MAX_PROPOSALS_PER_CONVERSATION
from .scope import ASSISTANT_PROPOSAL_PURPOSE, AssistantScope

PROPOSE_TOOL_NAME = "propose_brain_knowledge"
#: Where a reviewer opens the queue this proposal landed in. This is the route the
#: extracted Knowledge workspace serves.
REVIEW_URL = "/knowledge?view=brain"

MAX_TITLE_CHARS = 200
MAX_STATEMENT_CHARS = 2_000
MAX_BODY_CHARS = 12_000
MIN_TITLE_CHARS = 3
MIN_STATEMENT_CHARS = 12
MAX_SOURCE_NOTE_CHARS = 300

PERSONAL_PREFERENCE_DETECTED = "personal_preference_detected"
PROPOSAL_LIMIT_REACHED = "proposal_limit_reached"

#: The category the suggestion engine reports mapped onto a page type, as in the
#: source: a suggestion that names a folder still has to become a catalog type.
_CATEGORY_PAGE_TYPE: dict[str, str] = {
    "company": "company-description",
    "products": "product",
    "customers-and-icp": "icp",
    "messaging-and-voice": "messaging",
    "objections-and-competitors": "objection",
    "playbooks": "talk-track",
    "client-or-workspace": "segment",
}


class PersonalPreferenceRefused(KnowledgeServiceError):
    """The proposal reads as a personal preference, which is not shared knowledge."""

    code = PERSONAL_PREFERENCE_DETECTED


class ProposalLimitRefused(KnowledgeServiceError):
    """This conversation has filed as many proposals as it may."""

    code = PROPOSAL_LIMIT_REACHED


def _slugify(value: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")[:120]
    return base or "brain-note"


@dataclass(frozen=True)
class ProposalInput:
    """One submitted proposal, already bounded to what the Brain accepts."""

    title: str
    statement: str
    body: str = ""
    page_type: str = ""
    source_note: str = ""


def clean_proposal(
    *,
    title: object,
    statement: object,
    body: object = "",
    page_type: object = "",
    source_note: object = "",
) -> ProposalInput:
    """Trim and bound a proposal, refusing what cannot be a Brain page at all."""

    clean_title = str(title or "").strip()[:MAX_TITLE_CHARS]
    clean_statement = str(statement or "").strip()[:MAX_STATEMENT_CHARS]
    if len(clean_title) < MIN_TITLE_CHARS:
        raise KnowledgeServiceError(f"a proposal needs a title of at least {MIN_TITLE_CHARS} characters")
    if len(clean_statement) < MIN_STATEMENT_CHARS:
        raise KnowledgeServiceError(
            f"a proposal needs a statement of at least {MIN_STATEMENT_CHARS} characters"
        )
    return ProposalInput(
        title=clean_title,
        statement=clean_statement,
        body=str(body or "").strip()[:MAX_BODY_CHARS],
        page_type=str(page_type or "").strip(),
        source_note=str(source_note or "").strip()[:MAX_SOURCE_NOTE_CHARS],
    )


@dataclass(frozen=True)
class SubmittedProposal:
    """A proposal that now waits for review. Never an active piece of knowledge."""

    page_id: str
    slug: str
    page_type: str
    title: str
    review_url: str = REVIEW_URL
    activates_knowledge: bool = False
    status: str = "proposed"

    def as_payload(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "activates_knowledge": self.activates_knowledge,
            "page_id": self.page_id,
            "slug": self.slug,
            "page_type": self.page_type,
            "title": self.title,
            "review_url": self.review_url,
            "next_step": "Queued in Company Brain > Review for administrator acceptance.",
        }


def _resolve_page_type(*, suggestion: Any, requested: str) -> str:
    from organization_knowledge.business_pages import PAGE_CATALOG

    if requested in PAGE_CATALOG:
        return requested
    return _CATEGORY_PAGE_TYPE.get(str(getattr(suggestion, "category", "")), "messaging")


def submit_proposal(
    *,
    scope: AssistantScope,
    proposal: ProposalInput,
    request_id: str,
    proposals_used: int,
) -> SubmittedProposal:
    """File one proposal for review, or refuse with the reason.

    ``proposals_used`` comes from the receipt log, so the cap is the same number a
    reader can count after the fact.
    """

    if proposals_used >= MAX_PROPOSALS_PER_CONVERSATION:
        raise ProposalLimitRefused(
            f"At most {MAX_PROPOSALS_PER_CONVERSATION} Brain proposals may be created in one "
            "conversation."
        )

    from organization_knowledge import brain_review, brain_suggest

    suggestion = brain_suggest.suggest(
        text=f"{proposal.title}\n{proposal.statement}",
        title_hint=proposal.title,
        organization_id=str(scope.organization_id),
    )
    if suggestion.scope == "personal" and not proposal.page_type:
        raise PersonalPreferenceRefused(
            "This reads like a personal preference rather than shared company knowledge. "
            "A personal preference belongs in the caller's own settings, not the Company Brain."
        )

    page_type = _resolve_page_type(suggestion=suggestion, requested=proposal.page_type)
    now = timezone.now()
    slug = f"{_slugify(proposal.title)}-{uuid.uuid4().hex[:6]}"
    full_body = proposal.body if proposal.body else proposal.statement
    if proposal.body and proposal.statement not in proposal.body:
        full_body = f"{proposal.statement}\n\n{proposal.body}"
    source_ref = (
        f"assistant-chat:{now.date().isoformat()}:{_slugify(proposal.source_note or 'conversation')[:48]}"
    )
    context = scope.context(
        purpose=ASSISTANT_PROPOSAL_PURPOSE,
        request_id=request_id,
        permissions=(READ_PERMISSION, WRITE_PERMISSION),
    )
    created = brain_review.propose_page(
        context,
        page_type=page_type,
        title=proposal.title,
        slug=slug,
        body=full_body,
        as_of=now,
        author_kind="member",
        author_ref=f"user:{scope.actor_id}",
        folder=getattr(suggestion, "folder", "") or "general",
        category=suggestion.category,
        claims=[
            {
                "text": proposal.statement,
                "source_ref": source_ref,
                "observed_at": now,
                "confidence": "medium",
            }
        ],
    )
    return SubmittedProposal(
        page_id=str(created["page_id"]),
        slug=str(created["slug"]),
        page_type=page_type,
        title=proposal.title,
    )


def read_page_after_proposal(
    *,
    scope: AssistantScope,
    page_id: str,
    request_id: str,
) -> Mapping[str, Any] | None:
    """Read a proposal back for this reader, to prove it is not served as knowledge.

    Returns ``None`` when the page is not readable as accepted knowledge — which is
    the expected answer for a fresh proposal, and the one the API reports.
    """

    from organization_knowledge.brain_reads import read_accepted_page_by_id
    from organization_knowledge.services import KnowledgeNotFound

    context: KnowledgeRequestContext = scope.context(
        purpose=ASSISTANT_PROPOSAL_PURPOSE,
        request_id=f"{request_id}:proposal-readback",
    )
    try:
        return read_accepted_page_by_id(context, page_id=page_id)
    except KnowledgeNotFound:
        return None


__all__ = [
    "MAX_BODY_CHARS",
    "MAX_PROPOSALS_PER_CONVERSATION",
    "MAX_SOURCE_NOTE_CHARS",
    "MAX_STATEMENT_CHARS",
    "MAX_TITLE_CHARS",
    "MIN_STATEMENT_CHARS",
    "MIN_TITLE_CHARS",
    "PERSONAL_PREFERENCE_DETECTED",
    "PROPOSAL_LIMIT_REACHED",
    "PROPOSE_TOOL_NAME",
    "REVIEW_URL",
    "PersonalPreferenceRefused",
    "ProposalInput",
    "ProposalLimitRefused",
    "SubmittedProposal",
    "clean_proposal",
    "read_page_after_proposal",
    "submit_proposal",
]
