"""Fail-closed dependency checks shared by publication, review and retrieval."""

import hashlib
import time
from contextvars import ContextVar

from django.db.models import F, Q
from django.utils import timezone

from .models import AcceptedKnowledgeInvalidation, KnowledgeCandidateInput

COMPILER_KEY = "organization_knowledge_reflection"

#: ``unavailable_candidate_id_list`` results for the requests in flight on
#: this worker. The key carries the request id, which
#: ``KnowledgeRequestContext`` mints per request, so an entry is only ever
#: served back to the request that produced it; at most
#: ``_UNAVAILABLE_CACHE_LIMIT`` entries are kept and the oldest is dropped.
_UNAVAILABLE_CACHE: ContextVar[
    dict[tuple[str, str, str], tuple[float, tuple[str, ...]]] | None
] = ContextVar("ok_unavailable_candidate_cache", default=None)
_UNAVAILABLE_CACHE_LIMIT = 4
#: How long a materialized set may be served. The predicate is time-dependent
#: (``valid_until``/``retention_until`` against ``now``), so the cache is a short
#: within-request reuse, never a persistent answer: an entry older than this is a
#: miss even on the same key.
_UNAVAILABLE_CACHE_TTL_SECONDS = 2.0


def unavailable_candidate_ids(context):
    """SQL anti-join, so protected findings never enter paging or result counts."""
    rows = KnowledgeCandidateInput.all_objects.filter(organization_id=context.organization_id)
    valid = (
        rows.filter(
            accepted_revision__organization_id=context.organization_id,
            integrity_hash=F("accepted_revision__candidate_hash"),
            accepted_revision__projection__status="active",
            accepted_revision_id=F("accepted_revision__projection__current_revision_id"),
            accepted_revision__candidate__source_revision__knowledge_object__status="active",
            accepted_revision__candidate__source_revision_id=F(
                "accepted_revision__candidate__source_revision__knowledge_object__current_revision_id"
            ),
        )
        .filter(
            Q(accepted_revision__projection__required_access_grants=[])
            | Q(
                accepted_revision__projection__required_access_grants__contained_by=list(
                    context.access_grants
                )
            )
        )
        .filter(
            Q(accepted_revision__valid_until__isnull=True)
            | Q(accepted_revision__valid_until__gt=timezone.now())
        )
        .filter(
            Q(
                accepted_revision__candidate__source_revision__knowledge_object__retention_until__isnull=True
            )
            | Q(
                accepted_revision__candidate__source_revision__knowledge_object__retention_until__gt=timezone.now()
            )
        )
        .exclude(
            accepted_revision_id__in=AcceptedKnowledgeInvalidation.all_objects.filter(
                organization_id=context.organization_id,
            ).values("revision_id")
        )
    )
    return rows.exclude(id__in=valid.values("id")).values("candidate_id")


def unavailable_candidate_id_list(context) -> tuple[str, ...]:
    """``unavailable_candidate_ids`` resolved once per request.

    The anti-join below is five joins deep. Embedded in a predicate it is planned
    and executed once per statement, and one workspace read runs that predicate in
    six places (the page, its count, the revision-set hash, the contradiction
    references, the summary, the source rows and the relationship visibility), so
    the ids are materialized here and passed as a value: a hash anti-join over a
    small set instead of a nested SubPlan. The predicate is unchanged, so the rows
    it excludes are unchanged.

    The result is reused for at most ``_UNAVAILABLE_CACHE_TTL_SECONDS`` inside one
    request. It is not a persistent cache: the predicate compares ``valid_until``
    and ``retention_until`` with ``now``, and a request id is caller-supplied on
    replay paths, so a set served to a later, unrelated call could widen what is
    visible. Beyond that window the anti-join runs again.
    """

    # The cached value depends on the viewer's grants as well as on the tenant and
    # the request, and a request id is caller-supplied on some paths, so the key
    # carries a digest of the grants: two contexts can never swap a permissive
    # availability set for a restrictive one.
    key = (
        str(context.organization_id),
        str(context.request_id),
        hashlib.sha256(
            "\n".join(sorted(str(grant) for grant in context.access_grants)).encode("utf-8")
        ).hexdigest(),
    )
    cache = _UNAVAILABLE_CACHE.get() or {}
    cached = cache.get(key)
    if cached is not None and time.monotonic() - cached[0] < _UNAVAILABLE_CACHE_TTL_SECONDS:
        return cached[1]
    # The anti-join reads FORCE-ROW-LEVEL-SECURITY tables through the tier router,
    # so it runs inside the same organization bind every other routed read in this
    # package uses; without it a routed access is published with no alias and the
    # call is refused (or counted) as unbound.
    from .services import _bound_tenant_read

    with _bound_tenant_read(context.organization_id):
        resolved = tuple(
            str(value)
            for value in unavailable_candidate_ids(context).values_list(
                "candidate_id", flat=True
            )
        )
    entries = list(cache.items())[-(_UNAVAILABLE_CACHE_LIMIT - 1) :] if cache else []
    entries.append((key, (time.monotonic(), resolved)))
    _UNAVAILABLE_CACHE.set(dict(entries))
    return resolved


def clear_unavailable_candidate_memo() -> None:
    """Drop this context's memoized unavailable sets after a write that changes them.

    Only the current worker's context is cleared; another worker's entry still
    lives out its TTL. That is why every site that refuses or replays reads the
    predicate live; this keeps ordinary reads later in the same request exact.
    """

    _UNAVAILABLE_CACHE.set(None)


def candidate_inputs_available(context, candidate):
    if candidate.compiler_key != COMPILER_KEY:
        return candidate.claim_type != "reflection_finding"
    expected = candidate.derivation.get("reflection_inputs")
    if not isinstance(expected, list) or not expected or len(expected) > 100:
        return False
    actual = list(
        KnowledgeCandidateInput.all_objects.filter(
            organization_id=context.organization_id,
            candidate_id=candidate.id,
        )
        .order_by("position")
        .values("accepted_revision_id", "role", "integrity_hash")
    )
    normalized = [
        {**item, "accepted_revision_id": str(item["accepted_revision_id"])} for item in actual
    ]
    return (
        normalized == expected
        # Live, never the request memo: this check refuses (publication, replay,
        # lookup, authorization), and a replay or retry reuses the caller's request
        # id, so a memo entry can predate a retraction (#3619 fail-open).
        and not candidate.inputs.filter(
            candidate_id__in=unavailable_candidate_ids(context),
        ).exists()
    )


def candidate_source_ids(candidates):
    """Map candidate IDs to original evidence revisions, including opposition."""
    candidates = list(candidates)
    sources = {candidate.id: {candidate.source_revision_id} for candidate in candidates}
    reflected = [candidate.id for candidate in candidates if candidate.compiler_key == COMPILER_KEY]
    if not reflected:
        return sources
    for candidate_id, source_id in KnowledgeCandidateInput.all_objects.filter(
        organization_id=candidates[0].organization_id,
        candidate_id__in=reflected,
    ).values_list("candidate_id", "accepted_revision__candidate__source_revision_id"):
        sources[candidate_id].add(source_id)
    return sources
