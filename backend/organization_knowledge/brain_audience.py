"""The audience a nightly system reader may derive from, decided in one place.

Nightly dreaming runs as a system principal. It resolves no team, no visibility role
and no private author, and it holds no access grant, so what it may quote is exactly
what an organization member with zero special grants may read:

* a page whose visibility level and target that reader resolves
  (:func:`organization_knowledge.brain_visibility.page_is_visible`);
* a source-backed page only while its accepted projection is current, eligible and
  needs no grant (:func:`organization_knowledge.brain_reads._source_views`);
* a native page only while the sources its business metadata cites are still
  authorised (:func:`organization_knowledge.business_pages.authorize_sources`).

Every nightly consumer of page text, claim text or a source reference -- the signal
readers, link tending's snapshot, and the observations and proposals derived from
them -- asks :func:`org_audience_page_ids`. A refusal is ineligibility, never a
widening: a page this module cannot decide about is not returned.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date, datetime, time, timezone
from typing import Any

from .brain_visibility import VisibilityRefusal, page_is_visible, reader_identity
from .models import BrainPage
from .services import (
    READ_PERMISSION,
    KnowledgeAuthorizationError,
    KnowledgeRequestContext,
    KnowledgeServiceError,
)

#: The system actor whose reader identity is resolved. It is not a member, so the
#: identity resolves to nobody and the audience is the ``org`` level with no grants.
AUDIENCE_ACTOR_ID = "system:organization-knowledge-dreaming-audience"


def audience_context(organization_id: Any, *, request_id: str) -> KnowledgeRequestContext:
    """The system context the source gates are evaluated with: read-only, zero grants."""

    return KnowledgeRequestContext.from_system_principal(
        organization=str(organization_id),
        actor_id=AUDIENCE_ACTOR_ID,
        permission_scope=(READ_PERMISSION,),
        purpose="Read only the pages a zero-grant organization audience may quote.",
        request_id=request_id,
        system_actor_reason="Nightly dreaming derives from the org audience and nothing else.",
    )


def audience_night(as_of: date | datetime) -> datetime:
    """The instant the source gates are evaluated at: the night, never the wall clock."""

    if isinstance(as_of, datetime):
        return as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
    return datetime.combine(as_of, time.min, tzinfo=timezone.utc)


def org_audience_page_ids(
    pages: Sequence[BrainPage],
    *,
    organization_id: Any,
    using: str,
    as_of: date | datetime,
    organization: Any | None = None,
    context: KnowledgeRequestContext | None = None,
) -> set[uuid.UUID]:
    """The ids of ``pages`` one zero-grant org audience may read, and nothing more.

    Call inside the tenant scope binding: the source gate reads through the tenant's
    row-level security, and an unbound session reads no projection at all. A page
    missing from the result is ineligible: its title, body, claims and source
    references may not appear in any nightly observation, proposal or report.
    """

    rows = [page for page in pages if page is not None]
    if not rows:
        return set()
    if organization is None:
        from users.models import Organization

        organization = Organization.objects.using(using).filter(id=organization_id).first()
    if organization is None:
        return set()
    if context is None:
        context = audience_context(
            organization_id, request_id=f"{AUDIENCE_ACTOR_ID}:{uuid.uuid4()}"
        )
    now = audience_night(as_of)
    reader = reader_identity(context)
    visible: list[BrainPage] = []
    for page in rows:
        try:
            admitted, _reason = page_is_visible(page, reader, organization=organization)
        except VisibilityRefusal:
            admitted = False
        if admitted:
            visible.append(page)
    if not visible:
        return set()

    from .brain_reads import _source_views

    source_ids, source_views = _source_views(context, visible, using=using, now=now)
    allowed: set[uuid.UUID] = set()
    native: list[BrainPage] = []
    for page in visible:
        if page.id in source_ids:
            # A source-backed page is quotable only while its projection still resolves
            # for this audience: current, eligible, and requiring no access grant.
            if page.id in source_views:
                allowed.add(page.id)
            continue
        native.append(page)
    if not native:
        return allowed

    from .business_pages import authorize_sources

    for page in native:
        try:
            authorize_sources(context, page.business_metadata, historical=True)
        except (KnowledgeAuthorizationError, KnowledgeServiceError):
            continue
        allowed.add(page.id)
    return allowed


__all__ = [
    "AUDIENCE_ACTOR_ID",
    "audience_context",
    "audience_night",
    "org_audience_page_ids",
]
