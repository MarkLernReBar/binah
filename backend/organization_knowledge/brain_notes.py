"""Notes people add to the Brain: shared ones are proposed, personal ones stay private.

A shared note becomes a proposed Brain page. It is not read as company knowledge
until an administrator accepts it in Manage -> Review. The proposal keeps its
owner (``user:<id>``), a source reference and the date it was written. A personal
note is written to the actor-private Aria notepad, the same store Aria reads for
that one user, so it never reaches another person or the shared Brain.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import replace
from typing import Any

from django.utils import timezone
from django.utils.text import slugify

from . import brain_review
from .models import BrainPage
from .services import KnowledgeRequestContext, KnowledgeServiceError

CATEGORIES = (
    "Company",
    "Products",
    "Customers and ICP",
    "Messaging and voice",
    "Objections and competitors",
    "Playbooks",
    "Client and workspace notes",
)

_CATEGORY_HINTS = (
    ("Objections and competitors", ("objection", "competitor", "pushback", "versus", " vs ")),
    ("Messaging and voice", ("tone", "voice", "messaging", "wording", "subject line", "tagline")),
    ("Playbooks", ("playbook", "step 1", "steps", "when to run", "runbook")),
    ("Products", ("pricing", "package", "feature", "product", "plan includes")),
    ("Customers and ICP", ("customer", "icp", "segment", "buyer", "reply sla", "response time", "sla")),
    ("Client and workspace notes", ("client", "workspace", "account manager")),
)

_FILING_LINE = re.compile(r"\n*\s*Filed under \[\[[^\]]+\]\]\.?\s*$")
PERSONAL_NOTE_AGENT_KEY = "global_assistant"
SHARED_PAGE_PREFIX = "note"


def infer_category(title: str, text: str) -> str:
    """Return the best category for a note, or ``""`` when nothing fits."""

    haystack = f" {title} {text} ".lower()
    for category, words in _CATEGORY_HINTS:
        if any(word in haystack for word in words):
            return category
    return ""


def normalize_category(category: str, *, title: str, text: str) -> str:
    chosen = str(category or "").strip()
    if chosen:
        for known in CATEGORIES:
            if known.lower() == chosen.lower():
                return known
        raise KnowledgeServiceError(f"category must be one of: {', '.join(CATEGORIES)}")
    return infer_category(title, text)


def propose_shared_page(
    context: KnowledgeRequestContext,
    *,
    owner: str,
    title: str,
    text: str,
    category: str,
    source_ref: str,
    prefix: str = SHARED_PAGE_PREFIX,
) -> dict[str, Any]:
    title = str(title or "").strip()
    text = str(text or "").strip()
    if not title or not text:
        raise KnowledgeServiceError("a note needs a title and text")
    now = timezone.now()
    category = normalize_category(category, title=title, text=text)
    body = text if not category or f"[[{category}]]" in text else f"{text}\n\nFiled under [[{category}]]"
    slug = f"{prefix}-{slugify(title)[:150] or 'note'}-{uuid.uuid4().hex[:6]}"
    statement = _FILING_LINE.sub("", text).strip() or text
    brain_review.propose_page(
        replace(context, actor_id=owner),
        page_type=BrainPage.PageType.FACT,
        title=title[:255],
        slug=slug,
        body=body,
        as_of=now,
        author_kind=BrainPage.AuthorKind.MEMBER,
        author_ref=owner,
        claims=[{"text": statement, "source_ref": source_ref, "observed_at": now}],
    )
    return {
        "slug": slug,
        "title": title,
        "status": "proposed",
        "category": category,
        "source_ref": source_ref,
        "proposed_by": owner,
        "proposed_at": now.isoformat(),
    }


def write_personal_note(
    *, organization, user, title: str, text: str, category: str = ""
) -> dict[str, Any]:
    """Write one note to the user's private notepad. Nobody else can read it."""

    from .access_grants import effective_access_grants
    from .ports import write_private_note

    title = str(title or "").strip()
    text = str(text or "").strip()
    if not title or not text:
        raise KnowledgeServiceError("a note needs a title and text")
    category = normalize_category(category, title=title, text=text)
    now = timezone.now()
    file_path = f"/personal-{slugify(title)[:80] or 'note'}-{uuid.uuid4().hex[:6]}.md"
    header = f"# {title}\n\nSaved {now.date().isoformat()} by user:{user.pk}"
    if category:
        header += f" · {category}"
    # The actor-private Aria notepad belongs to ``ai_agents``; it registers the writer as a
    # port (``ai_agents.brain_ports``), so this module never imports ``ai_agents``.
    error = write_private_note(
        organization=organization,
        user=user,
        agent_key=PERSONAL_NOTE_AGENT_KEY,
        file_path=file_path,
        content=f"{header}\n\n{text}\n",
        source_grants=effective_access_grants(organization=organization, actor=user),
    )
    if error:
        raise KnowledgeServiceError(f"private note could not be saved: {error}")
    return {
        "scope": "personal",
        "title": title,
        "category": category,
        "saved_at": now.isoformat(),
        "private_path": f"/memories/agent{file_path}",
    }
