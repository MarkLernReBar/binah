"""Who owns a page, where its text came from and when: one answer per page.

An authored article reads it from its current revision. A native Brain page reads
the proposer from ``author_ref``, the source from its first accepted claim and
the date from its latest accepted revision. Owners are shown by display name.
"""

from __future__ import annotations

import uuid
from typing import Any

from tenancy.connection_manager import current_tenant_db_alias

from .brain_links import BRAIN_KEY_PREFIX
from .models import BrainClaim, BrainPage, BrainPageRevision
from .services import KnowledgeNotFound, KnowledgeRequestContext
from .wiki_articles import ARTICLE_KEY_PREFIX, _article_provenance, find_active_article

UNKNOWN_OWNER = "Owner not recorded"


def _display_name(organization_id, actor_ref: str) -> str:
    from users.models import UserProfile

    text = str(actor_ref or "").strip()
    if text.startswith("user:"):
        text = text[len("user:"):]
    if not text.isdigit():
        return {"aria": "Aria"}.get(text.split(":")[0], UNKNOWN_OWNER)
    profile = (
        UserProfile.objects.filter(organization_id=organization_id, user_id=int(text))
        .select_related("user")
        .first()
    )
    if profile is None:
        return UNKNOWN_OWNER
    return profile.user.get_full_name().strip() or profile.user.get_username()


def page_provenance(context: KnowledgeRequestContext, page_key: str) -> dict[str, Any]:
    org = context.organization_id
    if page_key.startswith(ARTICLE_KEY_PREFIX):
        obj = find_active_article(org, page_key)
        if obj is None:
            raise KnowledgeNotFound("Page unavailable")
        return _article_provenance(org, obj)
    if page_key.startswith(BRAIN_KEY_PREFIX):
        try:
            page_id = uuid.UUID(page_key[len(BRAIN_KEY_PREFIX):])
        except ValueError as exc:
            raise KnowledgeNotFound("Page unavailable") from exc
        page = (
            BrainPage.objects.for_organization(org)
            .filter(id=page_id, status=BrainPage.Status.ACCEPTED)
            .first()
        )
        if page is None:
            raise KnowledgeNotFound("Page unavailable")
        alias = current_tenant_db_alias()
        revision = (
            BrainPageRevision.objects.using(alias)
            .filter(organization_id=org, page=page)
            .order_by("-version")
            .first()
        )
        claim = (
            BrainClaim.objects.for_organization(org)
            .filter(page=page, status=BrainClaim.Status.ACCEPTED)
            .order_by("observed_at")
            .first()
        )
        saved_at = revision.created_at if revision is not None else page.as_of
        return {
            "owner": _display_name(org, page.author_ref),
            "saved_at": saved_at.isoformat(),
            "source": claim.source_ref if claim is not None else "No source recorded",
        }
    raise KnowledgeNotFound("Page unavailable")
