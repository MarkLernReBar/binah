"""Entity page members: cheap candidate ids first, full eligibility on a literal id list."""

from __future__ import annotations

from collections.abc import Iterator

from . import wiki_catalog_contracts as wire
from ._wiki_catalog_sources import (
    BATCH,
    Budget,
    ClaimMeta,
    Selector,
    VerificationProgress,
    claim_metadata_rows,
    identity_rows,
    scoped,
)
from .models import AcceptedKnowledgeProjection
from .services import KnowledgeRequestContext


def claim_members(
    context: KnowledgeRequestContext,
    selector: Selector,
    after: str,
    budget: Budget,
    *,
    maximum: int = BATCH,
    progress: VerificationProgress | None = None,
) -> Iterator[ClaimMeta]:
    if isinstance(selector.revision, wire.AcceptedClaim):
        rows = claim_metadata_rows(context, historical=True).filter(
            id=selector.revision.revision_id
        )
        while budget.rows:
            window = rows.filter(id__gt=after) if after else rows
            limit = min(BATCH, maximum, max(1, budget.rows // 2))
            batch = list(window.order_by("id")[:limit])
            if not batch:
                return
            budget.take(len(batch))
            for item in batch:
                yield ClaimMeta.model_validate(item)
            after = str(batch[-1]["id"])
        return
    # Every current member is its projection's current revision, so these ids are a
    # superset of the members, found without the eligibility tree. Hidden candidates
    # only move this request-local scan; they are never yielded or persisted.
    candidates = identity_rows(
        context, projections=scoped(AcceptedKnowledgeProjection, context), indexed=True
    ).filter(_key=selector.page_key)
    rows = claim_metadata_rows(context, indexed=True).filter(_key=selector.page_key)
    scan = max(after, progress.member_scan_after) if progress else after
    while budget.rows:
        limit = min(BATCH, maximum, max(1, budget.rows // 2))
        # One batch is the first `limit` members after the cursor, as one statement
        # once returned, so budget charges and resume points stay the same.
        batch = []
        while len(batch) < limit:
            if budget.candidate_batches == 0:
                break
            window = candidates.filter(id__gt=scan) if scan else candidates
            ids = list(window.order_by("id").values_list("id", flat=True)[:BATCH])
            if budget.candidate_batches is not None:
                budget.candidate_batches -= 1
            if not ids:
                # A fetched empty candidate batch is actual EOF, even if it used
                # the final batch allowance.
                budget.candidate_batches = None
                break
            found = list(rows.filter(id__in=ids).order_by("id")[: limit - len(batch)])
            batch += found
            scan = str(found[-1]["id"] if len(batch) == limit else ids[-1])
            if not batch and progress is not None and budget.candidate_batches is not None:
                progress.member_scan_after = scan
        if not batch:
            if budget.candidate_batches == 0:
                budget.rows = 0
            return
        budget.take(len(batch))
        for item in batch:
            yield ClaimMeta.model_validate(item)
        if budget.candidate_batches == 0:
            # canonical_verify uses rows=0 to distinguish a yield from EOF.
            budget.rows = 0
            return
