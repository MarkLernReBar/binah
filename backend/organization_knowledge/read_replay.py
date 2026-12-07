"""Current-authority eligibility guard for stored resolve replay results.

A resolve receipt is immutable evidence of what was answered, but replaying the
same request re-exposes its stored claims as a fresh answer. The advisor-pinned
repair (accepted-read-replay scope verdict, 2026-10-16) refuses the whole
resolve replay unless every stored claim still passes the current
accepted-source authority predicates. The stored payload, receipt, and result
hash are never rewritten: an ineligible replay raises
``KnowledgeIdempotencyConflict`` so the caller issues a fresh request instead.

The guard composes the existing tenant-scoped primitives rather than adding a
competing eligibility implementation: ``_wiki_catalog_queries.claim_lineage``
(scoped lineage), ``_wiki_catalog_sources.live_sources`` (live source),
``identity_access._authorized_projections`` (current grants and dependency
exclusion), and ``reflection_dependencies.candidate_inputs_available``
(candidate manifest). The catalog ``claim_rows`` population is deliberately
not reused: it adds graph-population claim-type exclusions the resolve read
path never applied.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence
from uuid import UUID

from django.db.models import F, OuterRef, Q
from django.utils import timezone

from .services import KnowledgeIdempotencyConflict, KnowledgeRequestContext

# ``resolve_accepted`` bounds its result by ``limit`` (1..100), so a stored
# resolve payload can never legitimately carry more claims than that bound.
MAX_STORED_CLAIMS = 100

# Pinned refusal message; the Aria adapter surfaces it as the generic
# platform_service_failed error with retryable:true and no retry loop.
STALE_REPLAY_MESSAGE = "stored resolve result is no longer eligible; request fresh context"


def _stale_replay() -> KnowledgeIdempotencyConflict:
    return KnowledgeIdempotencyConflict(STALE_REPLAY_MESSAGE)


def stored_claim_pairs(result: Mapping[str, Any]) -> tuple[tuple[UUID, UUID], ...]:
    """Extract typed ``(claim_id, projection_id)`` pairs, failing closed.

    A malformed, oversized, or internally inconsistent collection refuses the
    replay instead of being truncated, deduplicated, or reinterpreted: the
    stored bytes are attested by an immutable receipt and must not be edited
    into an eligible shape. A real resolve emits unique claim IDs, so any
    duplicate claim or pair is corrupted attestation and fails closed too.
    """

    if not isinstance(result, Mapping):
        raise _stale_replay()
    claims = result.get("claims")
    if not isinstance(claims, list):
        raise _stale_replay()
    if not claims:
        return ()
    if len(claims) > MAX_STORED_CLAIMS:
        raise _stale_replay()
    projection_by_claim: dict[UUID, UUID] = {}
    pairs: list[tuple[UUID, UUID]] = []
    for item in claims:
        if not isinstance(item, Mapping):
            raise _stale_replay()
        raw_claim = item.get("claim_id")
        raw_projection = item.get("projection_id")
        if not isinstance(raw_claim, str) or not isinstance(raw_projection, str):
            raise _stale_replay()
        try:
            claim_id = UUID(raw_claim)
            projection_id = UUID(raw_projection)
        except (TypeError, ValueError) as exc:
            raise _stale_replay() from exc
        if claim_id in projection_by_claim:
            # Duplicates never occur in a real resolve result; they mean the
            # attested payload was corrupted, and no entry is dropped.
            raise _stale_replay()
        projection_by_claim[claim_id] = projection_id
        pairs.append((claim_id, projection_id))
    return tuple(pairs)


def _eligible_current_revisions(
    context: KnowledgeRequestContext,
    *,
    claim_ids: Sequence[UUID],
):
    """One bulk query over the literal stored revision IDs.

    Each stored claim must still be an active projection's current revision,
    under the caller's current grants, with an unexpired accepted validity, no
    accepted invalidation, a live (active, non-deleted, non-tombstoned,
    non-expired) source object at the candidate's exact current source
    revision, and an access-policy binding that still matches its hash. Every
    predicate composes the existing accepted-source authority checks; none is
    new eligibility logic.
    """

    from ._wiki_catalog_queries import claim_lineage, point_value, scoped
    from ._wiki_catalog_sources import live_sources
    from .identity_access import _authorized_projections
    from .models import AcceptedKnowledgeInvalidation, AcceptedKnowledgeProjection
    from .models import KnowledgeAccessPolicy

    projections = (
        _authorized_projections(context, live=True)
        .filter(
            organization_id=context.organization_id,
            status=AcceptedKnowledgeProjection.Status.ACTIVE,
        )
        .filter(id=OuterRef("projection_id"))
    )
    source = live_sources(context).filter(id=OuterRef("_source_object"))
    policy = scoped(KnowledgeAccessPolicy, context).filter(
        id=OuterRef("access_policy_id"),
        policy_hash=OuterRef("access_policy_hash"),
        required_grants__contained_by=list(context.access_grants),
    )
    return (
        claim_lineage(context)
        .alias(
            _current=point_value(projections, "current_revision_id"),
            _policy_ref=point_value(projections, "access_policy_ref"),
        )
        .filter(id__in=list(claim_ids))
        .filter(
            _current__isnull=False,
            id=F("_current"),
            _source_object=point_value(source, "id"),
            _source_revision=F("_source_current"),
        )
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=timezone.now()))
        .exclude(id__in=scoped(AcceptedKnowledgeInvalidation, context).values("revision_id"))
        .filter(
            Q(access_policy_id__isnull=True, access_policy_hash="", _policy_ref="")
            | Q(access_policy_id=point_value(policy, "id"))
        )
        .select_related("projection", "candidate__source_revision__knowledge_object")
    )


def ensure_resolve_replay_current(
    context: KnowledgeRequestContext,
    *,
    stored_result: Mapping[str, Any],
) -> None:
    """Refuse the whole resolve replay when any stored claim went stale.

    Called only for ``operation == "resolve"`` inside the caller's open
    tenant transaction with the live organization bind, after the existing
    receipt, request-hash, result-hash, grant-hash and dependency replay
    checks. Non-resolve, mutation, and historical replays never pass through
    this guard. An empty valid claim collection needs no claim query.
    """

    from .reflection_dependencies import candidate_inputs_available

    pairs = stored_claim_pairs(stored_result)
    if not pairs:
        return
    claim_ids = list({claim_id for claim_id, _projection_id in pairs})
    rows = {row.id: row for row in _eligible_current_revisions(context, claim_ids=claim_ids)}
    for claim_id, projection_id in pairs:
        row = rows.get(claim_id)
        if row is None or row.projection_id != projection_id:
            raise _stale_replay()
    for candidate in {row.candidate for row in rows.values()}:
        if not candidate_inputs_available(context, candidate):
            raise _stale_replay()


__all__ = [
    "MAX_STORED_CLAIMS",
    "STALE_REPLAY_MESSAGE",
    "ensure_resolve_replay_current",
    "stored_claim_pairs",
]
