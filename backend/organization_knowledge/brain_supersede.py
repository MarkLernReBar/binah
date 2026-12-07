"""A new fact that replaces an older one, and the admin decision that retires the old one.

Retiring is a proposal like any other write to the shared Brain. Saying "this replaces
that" only records a pointer on the NEW, still-proposed claim (``supersedes_claim``). The
old claim keeps being served until an administrator decides:

* ``retire``: allowed only once the replacement has itself been accepted, so the Brain is
  never left with neither fact. The old claim becomes ``retired``. Every read path serves
  ``accepted`` claims only, so it leaves recall without any read change. Its row, source,
  date and owner stay for the audit trail.
* ``keep``: the administrator says both facts stand. The pointer is cleared.

Nothing here accepts a proposal; acceptance stays with ``brain_review.accept``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias

from . import brain_reads
from .brain_review import BrainReviewConflict, _require_native_page, _require_reviewer
from .models import BrainClaim
from .services import (
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _validate_context,
)

def _live(organization_id):
    """Accepted claims, plus proposed ones still waiting for a decision.

    A proposal that was dismissed keeps its ``proposed`` row but is decided, so it is not
    "already in the Brain", not "already waiting", and not a replacement worth retiring for.
    """

    waiting = Q(
        status=BrainClaim.Status.PROPOSED,
        review_decisions__isnull=True,
        page__review_decisions__isnull=True,
    )
    return BrainClaim.objects.for_organization(organization_id).filter(
        Q(status=BrainClaim.Status.ACCEPTED) | waiting
    )


MAX_RELATED_SCAN = 400
MAX_RETIREMENT_ROWS = 100
RETIREMENT_DECISIONS = ("retire", "keep")


def related_claim_rows(context: KnowledgeRequestContext, *, limit: int = MAX_RELATED_SCAN) -> list[dict[str, Any]]:
    """Accepted and pending claims of this organisation, newest first, for matching.

    The answer is the first ``limit`` NATIVE rows in that order, so the source-backed
    exclusion has to be decided before the window is cut. It is decided per window
    instead of for the whole Brain: a window is ``limit`` live claims, and only the
    pages of those rows are classified. That costs the rows this function answers with
    rather than the size of the library -- the whole-Brain classification it used to do
    read every page, every revision snapshot and every referenced claim. In staging before
    extraction into binah (2026-11-07), an empty queue took 5.4 s across 5,000 pages.
    A window whose rows are all source-backed moves the cursor forward, so the scan
    still reaches the first ``limit`` native rows and never returns a short answer early.
    """

    _validate_context(context, write=False)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        rows: list[dict[str, Any]] = []
        cursor: tuple[datetime, uuid.UUID] | None = None
        while len(rows) < limit:
            window = _live(context.organization_id)
            if cursor is not None:
                observed_at, claim_id = cursor
                window = window.filter(
                    Q(observed_at__lt=observed_at)
                    | Q(observed_at=observed_at, id__lt=claim_id)
                )
            claims = list(
                window.select_related("page").order_by("-observed_at", "-id")[:limit]
            )
            if not claims:
                break
            cursor = (claims[-1].observed_at, claims[-1].id)
            source_page_ids = brain_reads._source_backed_page_ids(
                context, using=alias, page_ids={claim.page_id for claim in claims}
            )
            for claim in claims:
                if claim.page_id in source_page_ids:
                    continue
                rows.append(
                    {
                        "claim_id": str(claim.id),
                        "page_slug": claim.page.slug,
                        "page_title": claim.page.title,
                        "text": claim.text,
                        "observed_at": claim.observed_at.isoformat(),
                        "source_ref": claim.source_ref,
                        "status": claim.status,
                    }
                )
                if len(rows) == limit:
                    break
        return rows


def existing_folders(context: KnowledgeRequestContext, *, limit: int = 40) -> list[str]:
    """Folders already in use, so Aria files new knowledge beside what is there."""

    from .models import BrainPage

    _validate_context(context, write=False)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        folders = (
            BrainPage.objects.for_organization(context.organization_id)
            .exclude(folder="")
            .order_by("folder")
            .values_list("folder", flat=True)
            .distinct()[:limit]
        )
        return [str(folder) for folder in folders]


def propose_replacement(
    context: KnowledgeRequestContext, *, new_page_id: uuid.UUID, old_claim_id: uuid.UUID
) -> dict[str, Any]:
    """Point the new proposal's claim at the accepted claim it would replace."""

    _validate_context(context, write=True)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        scoped = BrainClaim.objects.for_organization(context.organization_id)
        old = scoped.select_for_update().filter(id=old_claim_id).first()
        if old is None or old.status != BrainClaim.Status.ACCEPTED:
            raise KnowledgeNotFound("that fact is not in the Brain any more, so there is nothing to replace")
        # A fact on a source-backed page is read-only (brain_review): it is never nominated
        # for retirement from here, the same rule accept, edit and restore already apply.
        _require_native_page(
            context,
            old.page,
            using=alias,
            not_found_message="that fact is not in the Brain any more, so there is nothing to replace",
        )
        new = (
            scoped.select_for_update()
            .filter(page_id=new_page_id, status=BrainClaim.Status.PROPOSED)
            .order_by("observed_at", "id")
            .first()
        )
        if new is None:
            raise KnowledgeNotFound("the new proposal could not be found")
        if new.id == old.id:
            raise KnowledgeServiceError("a fact cannot replace itself")
        new.supersedes_claim = old
        new.save()
        return {"replaces_claim_id": str(old.id), "replaces_text": old.text}


def _row(old: BrainClaim, replacement: BrainClaim) -> dict[str, Any]:
    return {
        "claim_id": str(old.id),
        "text": old.text,
        "source_ref": old.source_ref,
        "observed_at": old.observed_at.isoformat(),
        "page_slug": old.page.slug,
        "page_title": old.page.title,
        "replacement": {
            "claim_id": str(replacement.id),
            "text": replacement.text,
            "status": replacement.status,
            "source_ref": replacement.source_ref,
            "observed_at": replacement.observed_at.isoformat(),
            "page_slug": replacement.page.slug,
            "page_title": replacement.page.title,
            "author_ref": replacement.page.author_ref,
        },
        "can_retire": replacement.status == BrainClaim.Status.ACCEPTED,
    }


def pending_retirements(context: KnowledgeRequestContext) -> list[dict[str, Any]]:
    """Accepted facts that a newer fact says it replaces, waiting for an administrator."""

    _validate_context(context, write=False)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        replacements = list(
            _live(context.organization_id)
            .filter(
                supersedes_claim__isnull=False,
                supersedes_claim__status=BrainClaim.Status.ACCEPTED,
            )
            .select_related("page", "supersedes_claim", "supersedes_claim__page")
            .order_by("-observed_at", "-id")[:MAX_RETIREMENT_ROWS]
        )
        return [_row(new.supersedes_claim, new) for new in replacements]


def decide_retirement(
    context: KnowledgeRequestContext,
    *,
    claim_id: uuid.UUID,
    decision: str,
    reviewer_role: str | None,
    reason: str = "",
) -> dict[str, Any]:
    _validate_context(context, write=True)
    _require_reviewer(context, reviewer_role)
    if decision not in RETIREMENT_DECISIONS:
        raise KnowledgeServiceError("decision must be retire or keep")
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        scoped = BrainClaim.objects.for_organization(context.organization_id)
        old = scoped.select_for_update().select_related("page").filter(id=claim_id).first()
        if old is None:
            raise KnowledgeNotFound("no fact with that id")
        if old.status != BrainClaim.Status.ACCEPTED:
            raise BrainReviewConflict("that fact is already retired or was never accepted")
        replacements = list(
            _live(context.organization_id)
            .select_for_update(of=("self",))
            .filter(supersedes_claim_id=old.id)
        )
        if not replacements:
            raise BrainReviewConflict("nothing is waiting to replace that fact")
        if decision == "keep":
            for new in replacements:
                new.supersedes_claim = None
                new.save()
            return {"claim_id": str(old.id), "decision": "keep", "status": old.status}
        if not any(new.status == BrainClaim.Status.ACCEPTED for new in replacements):
            raise BrainReviewConflict(
                "accept the new fact first, then retire the old one, so the Brain is never left without either"
            )
        # Retiring changes what recall serves, so a source-backed fact stays read-only here.
        _require_native_page(
            context,
            old.page,
            using=alias,
            not_found_message="no fact with that id",
        )
        old.status = BrainClaim.Status.RETIRED
        old.retired_by = context.actor_id
        old.retired_at = timezone.now()
        old.retired_reason = (str(reason or "").strip() or "Replaced by a newer fact.")[:2000]
        old.save()
        result = {"claim_id": str(old.id), "decision": "retire", "status": old.status}
    # A retired claim leaves the serving store the same way it leaves recall: the
    # publication reconciles the page on commit and retracts the accepted claim
    # that carried it. Gated by ``brain_publish_on_accept`` (default OFF); the
    # robust callback logs its own failure, so it can never fail this decision.
    page_id = old.page_id
    transaction.on_commit(
        lambda: _republish_page(context, page_id=page_id, using=alias),
        using=alias,
        robust=True,
    )
    return result


def _republish_page(
    context: KnowledgeRequestContext, *, page_id: Any, using: str
) -> None:
    from .brain_publication import publish_after_accept

    publish_after_accept(context, page_id=page_id, using=using)


def replacement_notes(
    context: KnowledgeRequestContext, claim_ids: list[str]
) -> dict[str, dict[str, str]]:
    """For queue rows: which of these proposed claims say they replace an older fact."""

    ids = []
    for raw in claim_ids:
        try:
            ids.append(uuid.UUID(str(raw)))
        except ValueError:
            continue
    if not ids:
        return {}
    _validate_context(context, write=False)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        rows = (
            BrainClaim.objects.for_organization(context.organization_id)
            .filter(id__in=ids, supersedes_claim__isnull=False)
            .select_related("supersedes_claim", "supersedes_claim__page")
        )
        return {
            str(row.id): {
                "claim_id": str(row.supersedes_claim.id),
                "text": row.supersedes_claim.text,
                "page_title": row.supersedes_claim.page.title,
                "observed_at": row.supersedes_claim.observed_at.isoformat(),
            }
            for row in rows
        }
