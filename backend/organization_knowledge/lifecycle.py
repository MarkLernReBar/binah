"""Accepted-knowledge lifecycle and bounded operational context runtime.

Raw intake and compiler candidates are deliberately non-activating.  The only
path that changes an accepted projection is ``publish_accepted`` after the
Organization Knowledge registry admits the exact candidate and evidence hashes.
"""

from __future__ import annotations

import hashlib
import math
import re
import time
import uuid
from collections import Counter, deque
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import islice
from typing import Any, Mapping, Protocol, Sequence
from urllib.parse import quote

from django.contrib.auth.base_user import AbstractBaseUser
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    IntegerField,
    Max,
    Min,
    OuterRef,
    Q,
    TextField,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias
from users.models import Organization

from .article_context import (
    articles_in_context_enabled,
    merge_article_judge_block,
    recall_article_candidates,
    select_articles,
)
from .effect_ledger import (
    EFFECT_RECORD_OBJECT_TYPES,
    NON_KNOWLEDGE_CLAIM_TYPES,
    OPERATIONAL_OUTCOME_CLAIM_TYPES,
    effect_citation_row,
    effect_entries_by_observation_ids,
    record_effect_from_observation,
)
from .fact_interpretation import interpret_claim_payload, validate_claim_payload
from .judgment_health import log_judge_skip
from .judgment_rerank import (
    RERANK_DEADLINE_SECONDS,
    RERANK_JOB,
    RERANK_MAX_CANDIDATES,
    RERANK_SKIP_DISABLED,
    RERANK_SKIP_NOT_NEEDED,
    RerankCandidate,
    judge_metadata,
    rerank_candidates,
    rerank_enabled,
    skipped_outcome,
)
from .object_types import load_organization_labels, require_object_type
from .models import (
    AcceptedKnowledgeInvalidation,
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRelationship,
    AcceptedKnowledgeRetraction,
    AcceptedKnowledgeRevision,
    BrainLink,
    BrainPage,
    KnowledgeAccessGrantAssignment,
    KnowledgeAccessPolicy,
    KnowledgeAccessReceipt,
    KnowledgeCandidate,
    KnowledgeEvidence,
    KnowledgeInvalidation,
    KnowledgeObject,
    KnowledgeOutcomeObservation,
    KnowledgeRevision,
    KnowledgeTombstone,
    normalize_anchor_refs,
    normalize_context_dimensions,
)
from .registries import (
    KnowledgeAdmissionDenied,
    OrganizationKnowledgeRegistry,
    OrganizationRegistryConfiguration,
    knowledge_registry,
)
from .services import (
    KnowledgeIdempotencyConflict,
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _bound_tenant_read,
    _canonical_json,
    _normalize,
    _parse_observed_at,
    _request_hash,
    _sha256,
    _validate_context,
)

MAX_EXPANSION_DEPTH = 3
MAX_EXPANSION_OBJECTS = 100
MAX_LIVE_READS = 8
MAX_CONTEXT_TOKENS = 16_000
MAX_LATENCY_MS = 10_000
MAX_COST_USD = 1.0
_CANDIDATE_KEYS = frozenset(
    {
        "claim_type",
        "subject_ref",
        "anchor_refs",
        "context_dimensions",
        "payload",
        "epistemic_class",
        "compiler_receipt_ref",
        "derivation",
    }
)
# `authored` is the article class (PRD Slice 1B): a caller may list it, and
# only article items ever carry it — a claim is never authored.
_EPISTEMIC_CLASSES = frozenset({"observed", "asserted", "derived", "predicted", "authored"})
_WORKSPACE_EPISTEMIC_CLASSES = frozenset({"observed", "asserted", "derived"})
_WORKSPACE_CURSOR_SALT = "organization_knowledge.workspace.v1"
_WORKSPACE_SELECTION_BATCH_SIZE = 500
_DERIVATION_MANIFEST_KEYS = frozenset(
    {
        "derivation_type",
        "compiler_key",
        "compiler_version",
        "input_evidence_hash",
        "input_hash",
        "output_schema_version",
        "run_receipt_ref",
        "result_hash",
        "tool_manifest_hash",
        "skill_manifest_hash",
        "model_ref",
        "prompt_ref",
    }
)


class CandidateCompiler(Protocol):
    """Typed port implemented by deterministic code or the sole agent runtime."""

    def compile(self, request: Mapping[str, Any]) -> Mapping[str, Any]: ...


class KnowledgeCursorStale(KnowledgeServiceError):
    """Raised when accepted knowledge changed after a workspace cursor was issued."""


class KnowledgeCurrentRevisionConflict(KnowledgeServiceError):
    """Raised when an operator decision was based on a superseded revision."""

    def __init__(self, *, expected: str, current: str | None) -> None:
        super().__init__("current accepted revision changed; reload before deciding")
        self.expected_current_revision_id = expected
        self.current_revision_id = current or ""


def _receipt_ref(row: KnowledgeAccessReceipt) -> dict[str, str]:
    return {"receipt_id": str(row.id), "request_id": row.request_id}


def _existing_replay(
    context: KnowledgeRequestContext,
    *,
    operation: str,
    request_hash: str,
    bind_access_grants: bool = False,
) -> tuple[dict[str, Any], KnowledgeAccessReceipt] | None:
    # BOUND TENANT (routed-access-binds slice 8): the receipt read below is a
    # routed org-scoped statement, and this helper is reached from every
    # lifecycle entry -- worker and request legs alike. The entries bind the
    # GUC; the tier token is what this adds. See services._bound_tenant_read
    # for the measured finding and the idiom.
    with _bound_tenant_read(context.organization_id):
        row = KnowledgeAccessReceipt.all_objects.filter(
            organization_id=context.organization_id,
            request_id=context.request_id,
        ).first()
        if row is None:
            return None
        if row.operation != operation or (
            row.request_hash and row.request_hash != request_hash
        ):
            raise KnowledgeIdempotencyConflict(
                f"request_id {context.request_id!r} was reused for a different request"
            )
        if not row.result_payload:
            raise KnowledgeIdempotencyConflict(
                "legacy receipt cannot replay a lifecycle operation safely"
            )
        if row.result_hash and row.result_hash != _sha256(row.result_payload):
            raise KnowledgeIdempotencyConflict("stored lifecycle result hash is invalid")
        if bind_access_grants and row.metadata.get("access_grants_hash") != _sha256(
            list(context.access_grants)
        ):
            raise KnowledgeIdempotencyConflict(
                "stored lifecycle result belongs to an obsolete access scope"
            )
        if bind_access_grants:
            from .reflection_dependencies import unavailable_candidate_ids

            # A stale dependency invalidates cached reads; fresh requests still use
            # the SQL visibility filter and can return unrelated authorized claims.
            # LIVE, never the per-request memo: a replay carries a caller-supplied
            # request id, so the memo written by the resolve this receipt came from
            # is still warm here and would answer "not invalidated" for up to
            # ``_UNAVAILABLE_CACHE_TTL_SECONDS`` after a retraction -- a fail-open
            # revocation (UX-F14 bisect, #3619 regression).
            if unavailable_candidate_ids(context).exists():
                raise KnowledgeIdempotencyConflict(
                    "reflection dependencies changed; request fresh context"
                )
        if operation == "resolve":
            # Resolve replays re-expose stored claims as a fresh answer; the
            # guard refuses a stale whole result without rewriting the receipt.
            from .read_replay import ensure_resolve_replay_current

            ensure_resolve_replay_current(context, stored_result=row.result_payload)
        return dict(row.result_payload), row


def _violated_constraint(exc: IntegrityError) -> str:
    """Name of the database constraint that rejected a write, else ``""``."""

    diag = getattr(exc.__cause__, "diag", None)
    return str(getattr(diag, "constraint_name", "") or "")


def _concurrent_winner(exc: IntegrityError, *, constraint_name: str, lookup):
    """Re-read the committed row that won a concurrent idempotent insert.

    Only the named idempotency constraint counts as a replay.  Any other
    constraint, or a conflict whose winner cannot be re-read, returns ``None``
    so the caller re-raises the original error.
    """

    if _violated_constraint(exc) != constraint_name:
        return None
    return lookup()


def _record_result(
    context: KnowledgeRequestContext,
    *,
    operation: str,
    request_hash: str,
    result: Mapping[str, Any],
    started: float,
    status: str = KnowledgeAccessReceipt.Status.SUCCEEDED,
    object_count: int = 0,
    target_revision_id: uuid.UUID | None = None,
    target_tombstone_id: uuid.UUID | None = None,
    requested_budgets: Mapping[str, Any] | None = None,
    enforced_budgets: Mapping[str, Any] | None = None,
    consumption: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    bind_access_grants: bool = False,
) -> KnowledgeAccessReceipt:
    result_payload = dict(result)
    result_hash = _sha256(result_payload)
    receipt_metadata = dict(metadata or {})
    receipt_metadata.setdefault("access_grants_hash", _sha256(list(context.access_grants)))
    receipt_fields = dict(
        organization_id=context.organization_id,
        request_id=context.request_id,
        actor_id=context.actor_id,
        permission_scope=list(context.permission_scope),
        purpose=context.purpose,
        operation=operation,
        status=status,
        object_count=max(0, int(object_count)),
        latency_ms=max(0, int((time.monotonic() - started) * 1000)),
        token_count=(consumption or {}).get("context_tokens"),
        cost_usd=(consumption or {}).get("cost_usd"),
        target_revision_id=target_revision_id,
        target_tombstone_id=target_tombstone_id,
        request_hash=request_hash,
        result_hash=result_hash,
        result_payload=result_payload,
        requested_budgets=dict(requested_budgets or {}),
        enforced_budgets=dict(enforced_budgets or {}),
        consumption=dict(consumption or {}),
        metadata=receipt_metadata,
    )
    # Callers hold ``transaction.atomic(using=current_tenant_db_alias())`` with
    # the organization scope bound; the savepoint is on that same alias.
    # BOUND TENANT (routed-access-binds slice 8): the create below routes the
    # receipt INSERT and its ``save``-time unique-validation read through the
    # tier router; the wrap publishes the token for both. See
    # services._bound_tenant_read.
    #
    # ROUND-7 HARDENING (coordinator security review, finding 1, HIGH,
    # 2026-11-08): the savepoint alias is now CAPTURED BEFORE the wrap and
    # threaded, never re-evaluated inside it. On every real path this is
    # byte-identical -- the wrap's legs that real paths can take (already
    # bound, flag off, roster unknown, keyless SHARED resolve) publish a
    # token whose effective alias equals the alias the caller's atomic
    # already transacts on -- so the earlier refutation's evidence stands
    # unchanged. What threading adds: on the one unreachable leg (an
    # in-process dedicated resolve with no publisher), the savepoint stays on
    # the caller's own open transaction, where a savepoint belongs, instead
    # of being redirected mid-unit by the publication. The INSERT still
    # routes through the tier router under the token on every leg.
    knowledge_alias = current_tenant_db_alias()
    #
    # ADJUDICATION (coordinator security review, finding 2, MEDIUM, REFUTED
    # on alias-equality evidence 2026-11-08): the savepoint below and the
    # caller's atomic CANNOT split on a constructible leg. The wrap never
    # changes the alias ``current_tenant_db_alias()`` reports for this scope:
    # the already-bound leg publishes nothing (the caller's own publisher
    # answered residency before the entry computed its alias -- middleware,
    # outbox delivery, ``TenantScopedCommand``, the ai_agents task identity
    # -- so entry alias == wrap alias); the keyless SHARED resolve publishes a
    # token whose effective alias IS the default database the entry's atomic
    # already transacts on; flag-off and roster-unknown publish nothing. The
    # authorization reads that produced ``result`` ran through the same wraps
    # on the same alias, so the receipt records a decision the same
    # connection family actually made. The one divergent leg -- an UNBOUND
    # caller for a DEDICATED organization -- redirects the wrapped statements
    # onto that tenant's own alias, where ``tenant_database_unit_if_unbound``
    # binds the GUC: the correct placement, not a split, and no product path
    # arrives there unbound (every publisher above binds a dedicated alias
    # before the entry runs).
    with _bound_tenant_read(context.organization_id):
        try:
            with transaction.atomic(using=knowledge_alias):
                return KnowledgeAccessReceipt.all_objects.create(**receipt_fields)
        except IntegrityError as exc:
            if _violated_constraint(exc) != "org_knowledge_receipt_request_uniq":
                raise
            # A concurrent writer committed this request_id first.  Its receipt is
            # returned only when every replay check passes and it hashes the exact
            # result this caller returns; the caller never pairs its own result
            # with a receipt for different content.
            replay = _existing_replay(
                context,
                operation=operation,
                request_hash=request_hash,
                bind_access_grants=bind_access_grants,
            )
            if replay is None:
                raise
            stored_result, row = replay
            if row.metadata.get("access_grants_hash") != receipt_metadata[
                "access_grants_hash"
            ]:
                raise KnowledgeIdempotencyConflict(
                    "concurrent lifecycle result belongs to a different access scope"
                ) from exc
            if row.status != status or _sha256(stored_result) != result_hash:
                raise KnowledgeIdempotencyConflict(
                    f"request_id {context.request_id!r} was recorded concurrently "
                    "with a different result"
                ) from exc
            return row


def _with_receipt(result: Mapping[str, Any], row: KnowledgeAccessReceipt) -> dict[str, Any]:
    receipt = _receipt_ref(row)
    # Slice 1B: a resolve result that carries articles attests to them in
    # its receipt by ref only. Other operations keep the exact prior shape.
    articles = result.get("articles") if isinstance(result, Mapping) else None
    if isinstance(articles, list):
        receipt["included_articles"] = [
            str(item.get("article_ref"))
            for item in articles
            if isinstance(item, Mapping) and item.get("article_ref")
        ]
    return {**dict(result), "receipt": receipt}


def _operational_receipt(
    row: KnowledgeAccessReceipt,
    result: Mapping[str, Any],
) -> dict[str, Any]:
    evidence_ids = sorted(
        {
            str(evidence["evidence_id"])
            for evidence in result.get("evidence", [])
            if isinstance(evidence, Mapping) and evidence.get("evidence_id")
        }
    )
    selection = result.get("selection") if isinstance(result.get("selection"), Mapping) else {}
    receipt: dict[str, Any] = {
        "receipt_id": str(row.id),
        "request_id": row.request_id,
        "consumer_surface": str(row.metadata.get("consumer_surface") or "platform"),
        "consumer_intent": str(row.metadata.get("intent") or "prepare_context"),
        "context_profile_ref": str(row.metadata.get("context_profile_ref") or "default"),
        "context_profile_revision": str(row.metadata.get("context_profile_revision") or "1"),
        "selection_hash": str(selection.get("selection_hash") or ""),
        "selected_dimensions": dict(selection.get("selected_dimensions") or {}),
        "included_claim_ids": [
            str(item.get("claim_id"))
            for item in selection.get("included", [])
            if isinstance(item, Mapping) and item.get("claim_id")
        ],
        "anchor_refs": list(selection.get("anchor_refs") or []),
        "included_claims": [
            {
                key: item[key]
                for key in (
                    "projection_id",
                    "claim_id",
                    "object_type",
                    "subject_ref",
                    "authority_key",
                )
                if item.get(key)
            }
            for item in selection.get("included", [])
            if isinstance(item, Mapping)
        ],
        "excluded_count": int(selection.get("excluded_count") or 0),
        "missing_required_sources": list(selection.get("missing_required_sources") or []),
        "evidence_policy_key": str(row.metadata.get("evidence_policy_key") or "accepted_only"),
        "evidence_policy_version": str(row.metadata.get("evidence_policy_version") or "v1"),
        "authorization_hops": ["platform_service_gateway", "organization_knowledge"],
        "limits_enforced": sorted(row.enforced_budgets),
        "evidence_ids": evidence_ids,
        "revision_ids": [str(claim["claim_id"]) for claim in result.get("claims", [])],
        "live_read_refs": [
            f"{item['capability_key']}:{item['canonical_id']}"
            for item in result.get("live_read_requirements", [])
        ],
        "disposition": result["status"],
        "result_hash": row.result_hash,
        "context_tokens_used": int(row.consumption.get("context_tokens", 0)),
    }
    # Slice 1B: article refs only (canonical `article:<slug>` keys, never
    # intake ids), and only when this result carries an articles section —
    # a replayed pre-article payload keeps its exact pinned receipt shape.
    if "articles" in result:
        receipt["included_articles"] = [
            str(item.get("article_ref"))
            for item in result.get("articles", [])
            if isinstance(item, Mapping) and item.get("article_ref")
        ]
    return receipt


def _accepted_revision(projection: AcceptedKnowledgeProjection) -> AcceptedKnowledgeRevision | None:
    if (
        projection.status != AcceptedKnowledgeProjection.Status.ACTIVE
        or not projection.current_revision_id
    ):
        return None
    # BOUND TENANT (routed-access-binds slice 8): the revision read below is a
    # routed org-scoped statement reached from every read entry. See
    # services._bound_tenant_read.
    with _bound_tenant_read(projection.organization_id):
        return AcceptedKnowledgeRevision.all_objects.filter(
            organization_id=projection.organization_id,
            projection_id=projection.id,
            id=projection.current_revision_id,
        ).first()


def _applicable_revision_maps(
    projections: Sequence[AcceptedKnowledgeProjection],
    *,
    organization_id: uuid.UUID,
    as_of: datetime,
    current_revision_by_id: Mapping[uuid.UUID, AcceptedKnowledgeRevision],
    current_evidence_by_revision: Mapping[uuid.UUID, list[dict[str, Any]]],
) -> tuple[dict[uuid.UUID, AcceptedKnowledgeRevision], dict[uuid.UUID, list[dict[str, Any]]]]:
    """Return each projection's revision applicable at ``as_of``, with evidence.

    A revision whose ``effective_at`` lies in the future must not replace an
    earlier rule before it takes effect: until ``as_of`` reaches the future
    revision's effective date, the applicable revision is the immutable
    predecessor on the supersedes chain. A read that explicitly plans ahead
    passes a future ``as_of`` and receives the future revision unchanged.
    Access and expiry rules are untouched -- the selected revision flows
    through the same downstream checks as the current pointer.
    """

    applicable: dict[uuid.UUID, AcceptedKnowledgeRevision] = {}
    evidence = {
        revision_id: list(rows) for revision_id, rows in current_evidence_by_revision.items()
    }
    pending: dict[uuid.UUID, AcceptedKnowledgeRevision] = {}
    for projection in projections:
        revision = current_revision_by_id.get(projection.current_revision_id)
        if revision is None or revision.projection_id != projection.id:
            continue
        if revision.effective_at <= as_of:
            applicable[projection.id] = revision
        else:
            pending[projection.id] = revision
    if pending:
        history_by_id = {
            revision.id: revision
            for revision in AcceptedKnowledgeRevision.all_objects.filter(
                organization_id=organization_id,
                projection_id__in=list(pending),
            ).select_related("candidate", "access_policy")
        }
        predecessors: list[AcceptedKnowledgeRevision] = []
        for projection_id, revision in pending.items():
            cursor = revision
            walked = {cursor.id}
            while cursor.supersedes_revision_id is not None:
                cursor = history_by_id.get(cursor.supersedes_revision_id)
                if cursor is None or cursor.id in walked or cursor.projection_id != projection_id:
                    break
                walked.add(cursor.id)
                if cursor.effective_at <= as_of:
                    applicable[projection_id] = cursor
                    predecessors.append(cursor)
                    break
        if predecessors:
            evidence.update(_evidence_rows_by_revision(predecessors))
    return applicable, evidence


def _evidence_rows(
    revision: AcceptedKnowledgeRevision,
    *,
    include_locator: bool = False,
) -> list[dict[str, Any]]:
    return _evidence_rows_by_revision(
        [revision],
        include_locator=include_locator,
    ).get(revision.id, [])


def _evidence_rows_by_revision(
    revisions: Sequence[AcceptedKnowledgeRevision],
    *,
    include_locator: bool = False,
) -> dict[uuid.UUID, list[dict[str, Any]]]:
    """Load evidence for a bounded accepted-revision population in one query."""

    if not revisions:
        return {}
    # BOUND TENANT (routed-access-binds slice 8): the genexpr below consults
    # each revision's ``candidate`` foreign key (a routed
    # ``KnowledgeCandidate`` read) and the filter below reads routed
    # ``KnowledgeEvidence`` rows. The bind is here rather than at the genexpr
    # frame because a generator frame has no name to bind at; the nearest
    # named frame is this one. See services._bound_tenant_read.
    with _bound_tenant_read(revisions[0].organization_id):
        from .reflection_dependencies import candidate_source_ids

        sources = candidate_source_ids(revision.candidate for revision in revisions)
        source_to_accepted: dict[uuid.UUID, list[uuid.UUID]] = {}
        for revision in revisions:
            for source_id in sources[revision.candidate_id]:
                source_to_accepted.setdefault(source_id, []).append(revision.id)
        evidence_by_accepted = {revision.id: [] for revision in revisions}
        rows = KnowledgeEvidence.all_objects.filter(
            organization_id=revisions[0].organization_id,
            revision_id__in=source_to_accepted,
        ).order_by("revision_id", "observed_at", "id")
        for row in rows:
            serialized = {
                "evidence_id": str(row.id),
                "source_type": row.source_type,
                "source_ref": row.source_ref,
                "observed_at": row.observed_at.isoformat(),
                **({"locator": dict(row.locator or {})} if include_locator else {}),
            }
            for accepted_revision_id in source_to_accepted.get(row.revision_id, []):
                evidence_by_accepted[accepted_revision_id].append(serialized)
    return evidence_by_accepted


def _candidate_hash_material(
    *,
    claim_type: str,
    subject_ref: str,
    anchor_refs: Sequence[str],
    context_dimensions: Mapping[str, Any],
    payload_hash: str,
    evidence_hash: str,
    derivation_hash: str,
    epistemic_class: str,
) -> dict[str, Any]:
    """Keep dimensionless v1 candidate hashes stable while binding scoped claims."""

    material = {
        "claim_type": claim_type,
        "subject_ref": subject_ref,
        "payload_hash": payload_hash,
        "evidence_hash": evidence_hash,
        "derivation_hash": derivation_hash,
        "epistemic_class": epistemic_class,
    }
    if context_dimensions:
        material["context_dimensions"] = dict(context_dimensions)
    if anchor_refs:
        material["anchor_refs"] = list(anchor_refs)
    return material


def _accepted_revision_for_key(
    context: KnowledgeRequestContext, idempotency_key: str
) -> AcceptedKnowledgeRevision | None:
    return AcceptedKnowledgeRevision.all_objects.filter(
        organization_id=context.organization_id,
        idempotency_key=idempotency_key,
    ).first()


def _replay_accepted_publication(
    context: KnowledgeRequestContext,
    previous: AcceptedKnowledgeRevision,
    *,
    request_hash: str,
    started: float,
) -> dict[str, Any]:
    """Replay a publication whose idempotency key already has a revision.

    This never changes the projection.  A different request for the same key
    fails closed; a stored receipt for this request_id replays byte-for-byte.
    """

    if previous.request_hash != request_hash:
        raise KnowledgeIdempotencyConflict("accepted publication mismatch")
    replay = _existing_replay(context, operation="publish_accepted", request_hash=request_hash)
    if replay is not None:
        return _with_receipt(*replay)
    result = {
        "projection_id": str(previous.projection_id),
        "accepted_revision_id": str(previous.id),
        "candidate_id": str(previous.candidate_id),
        "status": "accepted",
    }
    row = _record_result(
        context,
        operation="publish_accepted",
        request_hash=request_hash,
        result=result,
        started=started,
        object_count=1,
        target_revision_id=previous.candidate.source_revision_id,
    )
    return _with_receipt(result, row)


@dataclass(frozen=True)
class _CorrectionBasis:
    """Server-selected immutable publication semantics, never HTTP input."""

    policy: KnowledgeAccessPolicy | None
    request_hash: str


class KnowledgeCorrectionOwnerRequired(KnowledgeServiceError):
    def __init__(self, candidate: KnowledgeCandidate) -> None:
        super().__init__("correction requires the domain owner")
        self.candidate = candidate


def _correction_policy_grants(
    context: KnowledgeRequestContext, policy: KnowledgeAccessPolicy | None, policy_hash: str
) -> set[str]:
    if policy is None:
        if policy_hash:
            raise KnowledgeNotFound("accepted claim not found")
        return set()
    grants = policy.required_grants
    if (
        policy.organization_id != context.organization_id
        or not isinstance(grants, list)
        or not grants
        or any(not isinstance(value, str) or not value.strip() for value in grants)
        or grants != sorted(set(grants))
        or policy_hash != policy.policy_hash
        or policy.policy_hash
        != _sha256(
            {
                "policy_ref": policy.policy_ref,
                "version": policy.version,
                "required_grants": grants,
                "authority_key": policy.authority_key,
                "authority_receipt_ref": policy.authority_receipt_ref,
                "parent_policy_hash": (
                    policy.parent_policy.policy_hash if policy.parent_policy_id else ""
                ),
            }
        )
    ):
        raise KnowledgeNotFound("accepted claim not found")
    return set(grants)


def _correction_sources(
    context: KnowledgeRequestContext,
    original: KnowledgeRevision,
    replacement: KnowledgeRevision,
    objects: Mapping[uuid.UUID, KnowledgeObject],
    now: datetime,
) -> None:
    for source in (original, replacement):
        obj = objects.get(source.knowledge_object_id)
        if (
            source.organization_id != context.organization_id
            or obj is None
            or obj.status != KnowledgeObject.Status.ACTIVE
            or obj.deleted_at is not None
            or (obj.retention_until is not None and obj.retention_until <= now)
            or KnowledgeInvalidation.all_objects.filter(
                organization_id=context.organization_id, revision_id=source.id
            ).exists()
            or KnowledgeTombstone.all_objects.filter(
                organization_id=context.organization_id,
                provider_key=obj.provider_key,
                source_ref=obj.source_ref,
            ).exists()
        ):
            raise KnowledgeNotFound("accepted claim not found")
    if objects[replacement.knowledge_object_id].current_revision_id != replacement.id:
        raise KnowledgeNotFound("replacement candidate not found")
    if original.knowledge_object_id != replacement.knowledge_object_id:
        if objects[original.knowledge_object_id].current_revision_id != original.id:
            raise KnowledgeNotFound("accepted claim not found")
        return
    # The target's S1 may be superseded by S2 on this very object. Walk actual
    # immutable parent links, with strictly decreasing revision numbers.
    cursor = replacement
    while cursor.id != original.id:
        parent = KnowledgeRevision.all_objects.filter(
            organization_id=context.organization_id,
            knowledge_object_id=original.knowledge_object_id,
            id=cursor.supersedes_revision_id,
            revision_number__lt=cursor.revision_number,
        ).first()
        if parent is None:
            raise KnowledgeNotFound("replacement candidate not found")
        cursor = parent


def correct_accepted(
    context: KnowledgeRequestContext,
    *,
    organization: Organization,
    actor: AbstractBaseUser,
    registry: OrganizationKnowledgeRegistry,
    configuration: OrganizationRegistryConfiguration,
    expected_current_revision_id: str | uuid.UUID,
    candidate_id: str | uuid.UUID,
    reason: str,
) -> dict[str, Any]:
    """Authorize a human correction under locks before *any* replay disclosure."""
    from users.access_roles import TENANT_ADMIN_ROLES, resolve_actor_platform_role
    from users.command_center_read_model import find_user_by_id
    from users.command_center_service import resolve_active_membership_authority

    from .access_grants import effective_access_grants

    _validate_context(context, write=True)
    if (
        str(organization.pk) != str(context.organization_id)
        or str(actor.pk) != context.actor_id
        or not actor.is_authenticated
        or str(configuration.organization_id) != str(context.organization_id)
    ):
        raise KnowledgeNotFound("accepted claim not found")
    try:
        expected_id = uuid.UUID(str(expected_current_revision_id))
        replacement_id = uuid.UUID(str(candidate_id))
    except (TypeError, ValueError) as exc:
        raise KnowledgeNotFound("accepted claim not found") from exc
    reason = _normalize(reason, "reason", max_length=1000)
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        # Preserve decide_access_grant's order and serialization, but allow the
        # policy FK key-share checks of a publisher already holding a projection.
        # Appending a policy does not mutate the selected immutable row or ACL.
        policies = list(
            KnowledgeAccessPolicy.all_objects.select_for_update(no_key=True)
            .filter(organization_id=context.organization_id)
            .order_by("policy_ref", "-version", "-id")
        )
        authority = resolve_active_membership_authority(organization=organization, actor=actor)
        if authority is not None:
            list(
                KnowledgeAccessGrantAssignment.all_objects.select_for_update()
                .filter(
                    organization_id=context.organization_id, membership_id=authority.membership_id
                )
                .order_by("grant_key", "id")
            )
        original = (
            AcceptedKnowledgeRevision.all_objects.select_related(
                "candidate__source_revision", "access_policy"
            )
            .filter(organization_id=context.organization_id, id=expected_id)
            .first()
        )
        candidate = (
            KnowledgeCandidate.all_objects.select_related("source_revision")
            .filter(organization_id=context.organization_id, id=replacement_id)
            .first()
        )
        if original is None or candidate is None:
            raise KnowledgeNotFound("accepted claim not found")
        sources = (original.candidate.source_revision, candidate.source_revision)
        objects = {
            row.id: row
            for row in KnowledgeObject.all_objects.select_for_update()
            .filter(
                organization_id=context.organization_id,
                id__in=[source.knowledge_object_id for source in sources],
            )
            .order_by("id")
        }
        projection = (
            AcceptedKnowledgeProjection.all_objects.select_for_update()
            .filter(organization_id=context.organization_id, id=original.projection_id)
            .first()
        )
        # Refresh identity and grants after every potentially blocking lock.
        fresh_actor = find_user_by_id(str(actor.pk))
        if (
            fresh_actor is None
            or resolve_actor_platform_role(organization=organization, actor=fresh_actor)
            not in TENANT_ADMIN_ROLES
        ):
            raise KnowledgeNotFound("accepted claim not found")
        context = replace(
            context,
            access_grants=effective_access_grants(organization=organization, actor=fresh_actor),
        )
        if projection is None or projection.status != AcceptedKnowledgeProjection.Status.ACTIVE:
            raise KnowledgeNotFound("accepted claim not found")
        original_grants = _correction_policy_grants(
            context, original.access_policy, original.access_policy_hash
        )
        effective_grants = projection.required_access_grants
        if not isinstance(effective_grants, list) or any(
            not isinstance(value, str) or not value.strip() for value in effective_grants
        ):
            raise KnowledgeNotFound("accepted claim not found")
        required = original_grants | set(effective_grants)
        selected_policy = next(
            (row for row in policies if row.policy_ref == projection.access_policy_ref), None
        )
        selected_grants = _correction_policy_grants(
            context, selected_policy, selected_policy.policy_hash if selected_policy else ""
        )
        effective_policy = next(
            (
                row
                for row in policies
                if row.policy_ref == projection.access_policy_ref
                and row.required_grants == sorted(set(effective_grants))
            ),
            None,
        )
        if (
            bool(projection.access_policy_ref) != bool(selected_policy)
            or (selected_policy is not None and effective_policy is None)
            or (selected_policy is None and (original.access_policy_id or required))
            or not required <= selected_grants
            or not selected_grants <= set(context.access_grants)
        ):
            raise KnowledgeNotFound("accepted claim not found")
        if effective_policy is not None:
            _correction_policy_grants(context, effective_policy, effective_policy.policy_hash)
        now = timezone.now()
        if original.effective_at > now or (
            original.valid_until is not None and original.valid_until <= now
        ):
            raise KnowledgeNotFound("accepted claim not found")
        _correction_sources(context, *sources, objects, now)
        if AcceptedKnowledgeInvalidation.all_objects.filter(
            organization_id=context.organization_id, revision_id=original.id
        ).exists():
            raise KnowledgeNotFound("accepted claim not found")
        source_object = objects[candidate.source_revision.knowledge_object_id]
        if (
            candidate.subject_ref != projection.subject_ref
            or original.candidate.subject_ref != projection.subject_ref
            or objects[sources[0].knowledge_object_id].object_type != projection.object_type
            or source_object.object_type != projection.object_type
            or candidate.claim_type != original.claim_type
            or original.publisher_key != projection.publisher_key
        ):
            raise KnowledgeServiceError("replacement candidate must preserve the accepted identity")
        claim = registry.claim_types.get(original.claim_type)
        publisher = registry.publishers.get(original.publisher_key)
        route = registry.authorities.get(original.authority_key)
        if (
            claim is None
            or claim.risk_class != "low"
            or route is None
            or route.authority_type != "deterministic_policy"
        ):
            raise KnowledgeCorrectionOwnerRequired(candidate)
        if (
            publisher is None
            or publisher.version != original.publisher_version
            or route.version != original.authority_version
            or route.authority_type != original.authority_type
        ):
            raise KnowledgeServiceError("correction requires the original authority version")
        approval = f"organization-admin:{actor.pk}"
        try:
            registry.admit(
                configuration=configuration,
                publisher_key=original.publisher_key,
                claim_type=candidate.claim_type,
                authority_key=original.authority_key,
                evidence_hash=candidate.evidence_hash,
                candidate_hash=candidate.candidate_hash,
                approval_receipt_ref=approval,
            )
        except KnowledgeAdmissionDenied as exc:
            raise KnowledgeServiceError("correction authority is not enabled") from exc
        if KnowledgeAccessReceipt.all_objects.filter(
            organization_id=context.organization_id,
            operation="reject_candidate",
            status=KnowledgeAccessReceipt.Status.SUCCEEDED,
            metadata__candidate_id=str(candidate.id),
        ).exists():
            raise KnowledgeNotFound("replacement candidate not found")
        key = f"workspace-correct:{original.id}:{candidate.candidate_hash}"
        previous = _accepted_revision_for_key(context, key)
        pinned_policy = previous.access_policy if previous is not None else selected_policy
        if previous is not None:
            replay_grants = _correction_policy_grants(
                context, pinned_policy, previous.access_policy_hash
            )
            if not replay_grants <= set(context.access_grants):
                raise KnowledgeNotFound("accepted claim not found")
            if (
                previous.projection_id != projection.id
                or previous.candidate_id != candidate.id
                or previous.candidate_hash != candidate.candidate_hash
                or previous.supersedes_revision_id != original.id
                or previous.publisher_key != original.publisher_key
                or previous.publisher_version != original.publisher_version
                or previous.claim_type != original.claim_type
                or previous.effective_at != original.effective_at
                or previous.as_of != original.as_of
                or previous.valid_until != original.valid_until
                or previous.authority_key != original.authority_key
                or previous.authority_type != original.authority_type
                or previous.authority_version != original.authority_version
                or projection.current_revision_id != previous.id
                or previous.effective_at > now
                or (previous.valid_until is not None and previous.valid_until <= now)
                or AcceptedKnowledgeInvalidation.all_objects.filter(
                    organization_id=context.organization_id, revision_id=previous.id
                ).exists()
            ):
                raise KnowledgeNotFound("accepted claim not found")
        request_hash = _request_hash(
            "correct_accepted",
            str(original.id),
            str(projection.id),
            str(candidate.id),
            candidate.candidate_hash,
            approval,
            reason,
            original.publisher_key,
            original.publisher_version,
            original.authority_key,
            original.authority_type,
            original.authority_version,
            str(pinned_policy.id) if pinned_policy else None,
            pinned_policy.policy_hash if pinned_policy else "",
            original.effective_at.isoformat(),
            original.as_of.isoformat(),
            original.valid_until.isoformat() if original.valid_until else None,
        )
        if previous is not None:
            return _replay_accepted_publication(
                context, previous, request_hash=request_hash, started=time.monotonic()
            )
        if AcceptedKnowledgeRevision.all_objects.filter(
            organization_id=context.organization_id, candidate_id=candidate.id
        ).exists():
            raise KnowledgeNotFound("replacement candidate not found")
        if projection.current_revision_id != original.id:
            raise KnowledgeCurrentRevisionConflict(
                expected=str(original.id), current=str(projection.current_revision_id)
            )
        return publish_accepted(
            context,
            registry=registry,
            configuration=configuration,
            candidate_id=candidate.id,
            publisher_key=original.publisher_key,
            authority_key=original.authority_key,
            object_type=projection.object_type,
            idempotency_key=key,
            approval_receipt_ref=approval,
            effective_at=original.effective_at,
            as_of=original.as_of,
            valid_until=original.valid_until,
            contradiction_refs=original.contradiction_refs,
            access_policy_ref=selected_policy.policy_ref if selected_policy else "",
            expected_current_revision_id=original.id,
            decision_reason=reason,
            _correction_basis=_CorrectionBasis(selected_policy, request_hash),
        )


def publish_accepted(
    context: KnowledgeRequestContext,
    *,
    registry: OrganizationKnowledgeRegistry,
    configuration: OrganizationRegistryConfiguration,
    candidate_id: str | uuid.UUID,
    publisher_key: str,
    authority_key: str,
    object_type: str,
    idempotency_key: str,
    approval_receipt_ref: str = "",
    effective_at: datetime | None = None,
    as_of: datetime | None = None,
    valid_until: datetime | None = None,
    contradiction_refs: Sequence[str] = (),
    access_policy_ref: str = "",
    expected_current_revision_id: str | uuid.UUID | None = None,
    decision_reason: str = "",
    _correction_basis: _CorrectionBasis | None = None,
) -> dict[str, Any]:
    """Sole activation path for an admitted candidate and its exact hashes."""

    _validate_context(context, write=True)
    if str(configuration.organization_id) != str(context.organization_id):
        raise KnowledgeServiceError("registry configuration organization mismatch")
    try:
        candidate_uuid = uuid.UUID(str(candidate_id))
    except (TypeError, ValueError) as exc:
        raise KnowledgeNotFound("candidate not found") from exc
    publisher_key = _normalize(publisher_key, "publisher_key", max_length=120)
    authority_key = _normalize(authority_key, "authority_key", max_length=120)
    object_type = _normalize(object_type, "object_type", max_length=120)
    # Accepted projections share the one vocabulary with intake: a label that
    # maps to nothing is refused here too, never stored as unclassified.
    require_object_type(
        object_type,
        labels=load_organization_labels(context.organization_id),
    )
    idempotency_key = _normalize(idempotency_key, "idempotency_key", max_length=255)
    decision_reason = str(decision_reason or "").strip()[:1000]
    expected_revision_uuid = None
    if expected_current_revision_id:
        try:
            expected_revision_uuid = uuid.UUID(str(expected_current_revision_id))
        except (TypeError, ValueError) as exc:
            raise KnowledgeNotFound("expected accepted revision not found") from exc
    requested_effective_at = _parse_observed_at(effective_at) if effective_at is not None else None
    requested_as_of = _parse_observed_at(as_of) if as_of is not None else None
    requested_valid_until = _parse_observed_at(valid_until) if valid_until is not None else None
    validation_as_of = requested_as_of or requested_effective_at
    if (
        requested_valid_until is not None
        and validation_as_of is not None
        and requested_valid_until <= validation_as_of
    ):
        raise KnowledgeServiceError("valid_until must be after as_of")
    request_hash = _request_hash(
        "publish_accepted",
        str(candidate_uuid),
        publisher_key,
        authority_key,
        object_type,
        idempotency_key,
        approval_receipt_ref,
        requested_effective_at.isoformat() if requested_effective_at else "server_now",
        requested_as_of.isoformat() if requested_as_of else "effective_at",
        requested_valid_until.isoformat() if requested_valid_until else None,
        sorted(str(value) for value in contradiction_refs),
        str(access_policy_ref or "").strip(),
        str(expected_revision_uuid) if expected_revision_uuid else None,
        decision_reason,
    )
    if _correction_basis is not None:
        request_hash = _correction_basis.request_hash
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        replay = _existing_replay(context, operation="publish_accepted", request_hash=request_hash)
        if replay is not None:
            return _with_receipt(*replay)
        previous = _accepted_revision_for_key(context, idempotency_key)
        if previous is not None:
            return _replay_accepted_publication(
                context, previous, request_hash=request_hash, started=started
            )
        candidate = (
            KnowledgeCandidate.all_objects.select_related(
                "source_revision", "source_revision__knowledge_object"
            )
            .filter(
                organization_id=context.organization_id,
                id=candidate_uuid,
            )
            .first()
        )
        if candidate is None:
            raise KnowledgeNotFound("candidate not found")
        from .reflection_dependencies import candidate_inputs_available

        if not candidate_inputs_available(context, candidate):
            raise KnowledgeNotFound("candidate inputs are no longer available")
        if candidate.payload_hash != _sha256(candidate.payload):
            raise KnowledgeServiceError("candidate payload integrity validation failed")
        validate_claim_payload(candidate.payload, claim_type=candidate.claim_type)
        if candidate.candidate_hash != _sha256(
            _candidate_hash_material(
                claim_type=candidate.claim_type,
                subject_ref=candidate.subject_ref,
                anchor_refs=candidate.anchor_refs,
                context_dimensions=candidate.context_dimensions,
                payload_hash=candidate.payload_hash,
                evidence_hash=candidate.evidence_hash,
                derivation_hash=candidate.derivation_hash,
                epistemic_class=candidate.epistemic_class,
            )
        ):
            raise KnowledgeServiceError("candidate hash integrity validation failed")
        if candidate.compiler_key == "organization_knowledge_reflection":
            reflection_authority = registry.authorities.get(authority_key)
            if (
                candidate.claim_type != "reflection_finding"
                or reflection_authority is None
                or reflection_authority.authority_type != "human"
                or not approval_receipt_ref.strip()
            ):
                raise KnowledgeServiceError("reflection requires explicit human review")
        admission = registry.admit(
            configuration=configuration,
            publisher_key=publisher_key,
            claim_type=candidate.claim_type,
            authority_key=authority_key,
            evidence_hash=candidate.evidence_hash,
            candidate_hash=candidate.candidate_hash,
            approval_receipt_ref=approval_receipt_ref,
        )
        publisher = registry.publishers[publisher_key]
        authority = registry.authorities[authority_key]
        access_policy = (
            _correction_basis.policy if _correction_basis is not None
            else _access_policy_for_publication(context, access_policy_ref)
        )
        (
            projection,
            _created,
        ) = AcceptedKnowledgeProjection.all_objects.select_for_update().get_or_create(
            organization_id=context.organization_id,
            publisher_key=publisher_key,
            object_type=object_type,
            subject_ref=candidate.subject_ref,
        )
        # A concurrent writer for this idempotency key holds the projection lock
        # until it commits.  Re-read after the lock so it replays here instead of
        # failing the expected-revision check or the unique index.
        previous = _accepted_revision_for_key(context, idempotency_key)
        if previous is not None:
            return _replay_accepted_publication(
                context, previous, request_hash=request_hash, started=started
            )
        supersedes = _accepted_revision(projection)
        if expected_revision_uuid is not None:
            expected_revision = AcceptedKnowledgeRevision.all_objects.filter(
                organization_id=context.organization_id,
                id=expected_revision_uuid,
            ).first()
            if expected_revision is None:
                raise KnowledgeNotFound("expected accepted revision not found")
            if expected_revision.projection_id != projection.id:
                raise KnowledgeServiceError(
                    "replacement candidate must target the expected accepted projection"
                )
            if expected_revision.claim_type != candidate.claim_type:
                raise KnowledgeServiceError(
                    "replacement candidate must preserve the accepted claim type"
                )
            if supersedes is None or supersedes.id != expected_revision_uuid:
                raise KnowledgeCurrentRevisionConflict(
                    expected=str(expected_revision_uuid),
                    current=str(supersedes.id) if supersedes is not None else None,
                )
        effective_at = requested_effective_at or timezone.now()
        as_of = requested_as_of or effective_at
        valid_until = requested_valid_until
        if valid_until is not None and valid_until <= as_of:
            raise KnowledgeServiceError("valid_until must be after as_of")
        revision_fields = dict(
            organization_id=context.organization_id,
            projection=projection,
            candidate=candidate,
            revision_number=(supersedes.revision_number + 1 if supersedes else 1),
            claim_type=candidate.claim_type,
            anchor_refs=candidate.anchor_refs,
            context_dimensions=candidate.context_dimensions,
            epistemic_class=candidate.epistemic_class,
            payload=candidate.payload,
            payload_hash=candidate.payload_hash,
            evidence_hash=candidate.evidence_hash,
            candidate_hash=candidate.candidate_hash,
            derivation_hash=candidate.derivation_hash,
            publisher_key=publisher_key,
            publisher_version=publisher.version,
            authority_key=authority_key,
            authority_type=admission.authority_type,
            authority_version=authority.version,
            approval_receipt_ref=approval_receipt_ref,
            admission_receipt=admission.__dict__,
            derivation=candidate.derivation,
            derivation_manifest=candidate.derivation_manifest,
            derivation_manifest_hash=candidate.derivation_manifest_hash,
            access_policy=access_policy,
            access_policy_hash=(access_policy.policy_hash if access_policy else ""),
            effective_at=effective_at,
            as_of=as_of,
            valid_until=valid_until,
            contradiction_refs=sorted({str(value) for value in contradiction_refs}),
            supersedes_revision_id=supersedes.id if supersedes else None,
            request_hash=request_hash,
            idempotency_key=idempotency_key,
        )
        try:
            with transaction.atomic(using=knowledge_alias):
                revision = AcceptedKnowledgeRevision.all_objects.create(**revision_fields)
        except IntegrityError as exc:
            previous = _concurrent_winner(
                exc,
                constraint_name="org_accepted_revision_idempotency_uniq",
                lookup=lambda: _accepted_revision_for_key(context, idempotency_key),
            )
            if previous is None:
                raise
            return _replay_accepted_publication(
                context, previous, request_hash=request_hash, started=started
            )
        projection.current_revision_id = revision.id
        projection.status = AcceptedKnowledgeProjection.Status.ACTIVE
        projection.context_dimensions = candidate.context_dimensions
        projection.search_document = _canonical_json(
            {
                "publisher_key": projection.publisher_key,
                "object_type": projection.object_type,
                "subject_ref": projection.subject_ref,
                "context_dimensions": candidate.context_dimensions,
                "payload": candidate.payload,
            }
        ).lower()
        projection.access_policy_ref = access_policy.policy_ref if access_policy else ""
        projection.required_access_grants = access_policy.required_grants if access_policy else []
        projection.save(
            update_fields=[
                "current_revision_id",
                "status",
                "context_dimensions",
                "search_document",
                "access_policy_ref",
                "required_access_grants",
                "updated_at",
            ]
        )
        result = {
            "projection_id": str(projection.id),
            "accepted_revision_id": str(revision.id),
            "candidate_id": str(candidate.id),
            "status": "accepted",
            "supersedes_revision_id": (str(supersedes.id) if supersedes is not None else None),
            "authority": {
                "key": authority.key,
                "type": authority.authority_type,
                "version": authority.version,
            },
            "evidence_hash": candidate.evidence_hash,
            "candidate_hash": candidate.candidate_hash,
            "derivation_hash": candidate.derivation_hash,
        }
        row = _record_result(
            context,
            operation="publish_accepted",
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=1,
            target_revision_id=candidate.source_revision_id,
            metadata={"decision_reason": decision_reason} if decision_reason else None,
        )
        from . import brain_external_ingest

        brain_external_ingest.sync_accepted_revision_to_brain_signal(
            context, revision, projection=projection
        )
    return _with_receipt(result, row)


def retract_accepted(
    context: KnowledgeRequestContext,
    *,
    projection_id: str | uuid.UUID,
    reason: str,
    authority_key: str,
    authority_receipt_ref: str,
    idempotency_key: str,
    expected_current_revision_id: str | uuid.UUID | None = None,
) -> dict[str, Any]:
    _validate_context(context, write=True)
    try:
        projection_uuid = uuid.UUID(str(projection_id))
    except (TypeError, ValueError) as exc:
        raise KnowledgeNotFound("accepted projection not found") from exc
    reason = _normalize(reason, "reason", max_length=255)
    authority_key = _normalize(authority_key, "authority_key", max_length=120)
    authority_receipt_ref = _normalize(
        authority_receipt_ref, "authority_receipt_ref", max_length=512
    )
    idempotency_key = _normalize(idempotency_key, "idempotency_key", max_length=255)
    expected_revision_uuid = None
    if expected_current_revision_id:
        try:
            expected_revision_uuid = uuid.UUID(str(expected_current_revision_id))
        except (TypeError, ValueError) as exc:
            raise KnowledgeNotFound("expected accepted revision not found") from exc
    request_hash = _request_hash(
        "retract_accepted",
        str(projection_uuid),
        reason,
        authority_key,
        authority_receipt_ref,
        idempotency_key,
        str(expected_revision_uuid) if expected_revision_uuid else None,
    )
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        replay = _existing_replay(context, operation="retract_accepted", request_hash=request_hash)
        if replay is not None:
            return _with_receipt(*replay)
        previous = (
            AcceptedKnowledgeRetraction.all_objects.select_related("revision__candidate")
            .filter(
                organization_id=context.organization_id,
                idempotency_key=idempotency_key,
            )
            .first()
        )
        if previous is not None:
            if previous.request_hash != request_hash:
                raise KnowledgeIdempotencyConflict("accepted retraction mismatch")
            result = {
                "projection_id": str(previous.projection_id),
                "accepted_revision_id": str(previous.revision_id),
                "status": "retracted",
            }
            row = _record_result(
                context,
                operation="retract_accepted",
                request_hash=request_hash,
                result=result,
                started=started,
                object_count=1,
                target_revision_id=previous.revision.candidate.source_revision_id,
            )
            return _with_receipt(result, row)
        projection = (
            AcceptedKnowledgeProjection.all_objects.select_for_update()
            .filter(
                organization_id=context.organization_id,
                id=projection_uuid,
            )
            .first()
        )
        if projection is None or not projection.current_revision_id:
            raise KnowledgeNotFound("accepted projection not found")
        revision = _accepted_revision(projection)
        if revision is None:
            raise KnowledgeNotFound("active accepted revision not found")
        if expected_revision_uuid is not None and revision.id != expected_revision_uuid:
            raise KnowledgeCurrentRevisionConflict(
                expected=str(expected_revision_uuid),
                current=str(revision.id),
            )
        if authority_key != revision.authority_key:
            raise KnowledgeServiceError("retraction authority must match publication authority")
        AcceptedKnowledgeRetraction.all_objects.create(
            organization_id=context.organization_id,
            projection=projection,
            revision=revision,
            reason=reason,
            authority_key=authority_key,
            authority_receipt_ref=authority_receipt_ref,
            request_hash=request_hash,
            idempotency_key=idempotency_key,
        )
        projection.status = AcceptedKnowledgeProjection.Status.RETRACTED
        projection.save(update_fields=["status", "updated_at"])
        from .reflection_dependencies import clear_unavailable_candidate_memo

        clear_unavailable_candidate_memo()
        result = {
            "projection_id": str(projection.id),
            "accepted_revision_id": str(revision.id),
            "status": "retracted",
        }
        row = _record_result(
            context,
            operation="retract_accepted",
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=1,
            target_revision_id=revision.candidate.source_revision_id,
        )
    return _with_receipt(result, row)


def invalidate_accepted_for_tombstone(
    *,
    context: KnowledgeRequestContext,
    tombstone: KnowledgeTombstone,
) -> list[str]:
    """Invalidate every accepted claim derived from a tombstoned raw source."""

    revision_ids = KnowledgeRevision.all_objects.filter(
        organization_id=context.organization_id,
        knowledge_object__provider_key=tombstone.provider_key,
        knowledge_object__source_ref=tombstone.source_ref,
    ).values_list("id", flat=True)
    accepted = AcceptedKnowledgeRevision.all_objects.select_related("projection").filter(
        organization_id=context.organization_id,
        candidate__source_revision_id__in=revision_ids,
    )
    invalidated: list[str] = []
    for revision in accepted:
        AcceptedKnowledgeInvalidation.all_objects.get_or_create(
            organization_id=context.organization_id,
            tombstone=tombstone,
            revision=revision,
            defaults={"reason": tombstone.reason},
        )
        projection = revision.projection
        if projection.current_revision_id == revision.id:
            projection.status = AcceptedKnowledgeProjection.Status.INVALIDATED
            projection.save(update_fields=["status", "updated_at"])
        invalidated.append(str(revision.id))
    if invalidated:
        from .reflection_dependencies import clear_unavailable_candidate_memo

        clear_unavailable_candidate_memo()
    return sorted(set(invalidated))


RECALL_MIN_TERM_CHARS = 3
RECALL_MAX_TERMS = 6

_RECALL_TERM_RE = re.compile(r"[a-z0-9]+")
_RECALL_STOPWORDS = frozenset(
    {
        "about",
        "against",
        "and",
        "are",
        "been",
        "between",
        "can",
        "could",
        "did",
        "does",
        "for",
        "from",
        "have",
        "how",
        "into",
        "not",
        "onto",
        "our",
        "over",
        "should",
        "that",
        "the",
        "their",
        "them",
        "there",
        "they",
        "this",
        "under",
        "upon",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "would",
        "your",
    }
)


def _recall_terms(query: str) -> list[str]:
    """Query terms: lowercase alphanumeric runs of at least 3 characters.

    First occurrences only, at most ``RECALL_MAX_TERMS``. Shorter tokens (``of``,
    ``q1``) and duplicates never make it into the term set: they match too
    broadly to rank with and never survive as usable terms. When at least one
    substantive term is present, conversational stopwords are dropped so an
    anchorless recall query does not scan every projection containing ``how`` or
    ``our``.
    """
    terms: list[str] = []
    seen: set[str] = set()
    for term in _RECALL_TERM_RE.findall(str(query or "").lower()):
        if len(term) >= RECALL_MIN_TERM_CHARS and term not in seen:
            seen.add(term)
            terms.append(term)
    substantive = [term for term in terms if term not in _RECALL_STOPWORDS]
    chosen = substantive if substantive else terms
    return chosen[:RECALL_MAX_TERMS]


def _ranked_recall_queryset(
    queryset,
    query: str,
    *,
    deterministic_order: Sequence[str],
):
    """Filter to phrase-or-term matches and rank by relevance before any cut.

    Ranking (G1/G1b): whole-phrase hit first, then the number of distinct
    matched terms, then the caller's deterministic key. The ranking is
    applied before the scan cap and before the limit, so a relevance-blind
    cut can no longer drop a better row in favor of a smaller id. A query
    with no usable term keeps exactly today's whole-phrase match behavior
    and ordering. Anchored narrowing is not routed through here.

    Matching uses plain ``LIKE`` on a lowercased phrase, not ``icontains``:
    the projection stores a lowercased search document, so the two are
    equivalent here, but Django compiles ``icontains`` to
    ``UPPER(col) LIKE UPPER(pattern)`` on PostgreSQL, which the trigram GIN
    index cannot serve — while a lowercase ``LIKE`` hits ``ok_accepted_search_gin``.
    """
    phrase = str(query or "").strip().lower()
    terms = _recall_terms(phrase)
    if not terms:
        return queryset.filter(search_document__contains=phrase).order_by(*deterministic_order)
    match = Q(search_document__contains=phrase)
    term_conditions = []
    for term in terms:
        match |= Q(search_document__contains=term)
        term_conditions.append(
            Case(
                When(search_document__contains=term, then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            )
        )
    phrase_hit = Case(
        When(search_document__contains=phrase, then=Value(1)),
        default=Value(0),
        output_field=IntegerField(),
    )
    terms_matched = term_conditions[0]
    for condition in term_conditions[1:]:
        terms_matched = terms_matched + condition
    return (
        queryset.filter(match)
        .annotate(_recall_phrase_hit=phrase_hit, _recall_terms_matched=terms_matched)
        .order_by("-_recall_phrase_hit", "-_recall_terms_matched", *deterministic_order)
    )


def _judge_order_for(
    context: KnowledgeRequestContext,
    *,
    query: str,
    candidates: Sequence[RerankCandidate],
    enabled: bool,
    deadline: float | None = None,
) -> tuple[tuple[int, ...] | None, dict[str, Any]]:
    """One judge step for a read path: new window order, or ``None`` on skip.

    Returns the judged order over the candidate window and the PRD 5.4 judge
    metadata block for the receipt. Any failure fails closed to the recall
    order (``None``) and logs ``okl.judge.skipped``; nothing raises to the
    read because the judge failed. ``deadline`` is the read's shared
    monotonic deadline (PRD Slice 1B: one deadline for the whole read, claim
    and article rerank together); ``None`` keeps the job's own default.
    """
    if not str(query or "").strip() or len(candidates) < 2:
        return None, judge_metadata(skipped_outcome(RERANK_SKIP_NOT_NEEDED))
    if not enabled:
        return None, judge_metadata(skipped_outcome(RERANK_SKIP_DISABLED))
    outcome = rerank_candidates(
        organization_id=context.organization_id,
        query=query,
        candidates=candidates,
        deadline=deadline,
    )
    if not outcome.applied and outcome.skip_reason:
        log_judge_skip(
            organization_id=context.organization_id,
            job=RERANK_JOB,
            reason_code=outcome.skip_reason,
        )
    return (outcome.order if outcome.applied else None), judge_metadata(outcome)


def resolve_accepted(
    context: KnowledgeRequestContext,
    *,
    query: str,
    object_types: Sequence[str] = (),
    limit: int = 20,
) -> dict[str, Any]:
    _validate_context(context, write=False)
    query = _normalize(query, "query", max_length=512).lower()
    if not 1 <= int(limit) <= 100:
        raise KnowledgeServiceError("limit must be between 1 and 100")
    normalized_types = tuple(
        _normalize(value, "object_type", max_length=120) for value in object_types
    )
    request_hash = _request_hash("resolve", query, sorted(normalized_types), int(limit))
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        replay = _existing_replay(
            context,
            operation="resolve",
            request_hash=request_hash,
            bind_access_grants=True,
        )
        if replay is not None:
            return _with_receipt(*replay)
        relationship_evidence_projection_ids = _evidence_only_projection_ids(
            _visible_relationship_queryset(context)
        )
        projections = (
            _authorized_projections(context)
            .filter(
                organization_id=context.organization_id,
                status=AcceptedKnowledgeProjection.Status.ACTIVE,
            )
            .exclude(id__in=relationship_evidence_projection_ids)
        )
        if normalized_types:
            projections = projections.filter(object_type__in=normalized_types)
        ranked_projections = _ranked_recall_queryset(
            projections, query, deterministic_order=("id",)
        )
        judge_flag = rerank_enabled(context)
        articles_flag = articles_in_context_enabled(context)
        # One monotonic deadline for the whole read (PRD Slice 1B): the claim
        # rerank and the article rerank share it, so a read with articles
        # still lands inside 2.0 s, not 4.0 s. The article rerank runs only
        # when the judge itself is enabled, so the deadline exists only then.
        judge_deadline = time.monotonic() + RERANK_DEADLINE_SECONDS if judge_flag else None
        team_notes_only = str(getattr(context, "purpose", "") or "").startswith(
            "agent_context_team_notes:"
        )
        fetch_limit = max(int(limit), RERANK_MAX_CANDIDATES) if judge_flag else int(limit)
        selected: list[tuple[AcceptedKnowledgeProjection, AcceptedKnowledgeRevision]] = []
        # BOUND TENANT (routed-access-binds slice 8): the slice below EVALUATES
        # the ranked-projections queryset, and the evaluation -- not the
        # builders above it -- is the routed org-scoped statement the tier
        # router observes inside this frame. The flag reads above stay
        # outside the bind on purpose: they read ``users.Organization``, a
        # benign platform read the campaign rules must receive no bind. See
        # services._bound_tenant_read.
        if team_notes_only:
            judge_order = None
            judge_block = judge_metadata(skipped_outcome(RERANK_SKIP_NOT_NEEDED))
        else:
            with _bound_tenant_read(context.organization_id):
                for projection in ranked_projections[:fetch_limit]:
                    revision = _accepted_revision(projection)
                    if revision is None:
                        continue
                    selected.append((projection, revision))
            judge_candidates = [
                RerankCandidate(
                    ref=str(revision.id),
                    object_type=projection.object_type,
                    subject_ref=projection.subject_ref,
                    text=str(_accepted_claim_text(revision.payload, claim_type=revision.claim_type)),
                )
                for projection, revision in selected[:RERANK_MAX_CANDIDATES]
            ]
            judge_order, judge_block = _judge_order_for(
                context,
                query=query,
                candidates=judge_candidates,
                enabled=judge_flag,
                deadline=judge_deadline,
            )
            if judge_order is not None:
                judged_window = selected[:RERANK_MAX_CANDIDATES]
                rest = selected[RERANK_MAX_CANDIDATES:]
                selected = [judged_window[index] for index in judge_order] + rest
            selected = selected[: int(limit)]
        contradiction_refs_by_revision = (
            _authorized_current_contradiction_refs(
                context,
                [revision.id for _projection, revision in selected],
                as_of=timezone.now(),
            )
            if selected
            else {}
        )
        evidence_by_revision = _evidence_rows_by_revision(
            [revision for _projection, revision in selected]
        )
        claims: list[dict[str, Any]] = []
        for projection, revision in selected:
            payload = revision.payload
            text = _accepted_claim_text(payload, claim_type=revision.claim_type)
            claims.append(
                {
                    "claim_id": str(revision.id),
                    "projection_id": str(projection.id),
                    "object_type": projection.object_type,
                    "subject_ref": projection.subject_ref,
                    "text": str(text)[:4000],
                    "payload": payload,
                    "authority": {
                        "key": revision.authority_key,
                        "type": revision.authority_type,
                        "version": revision.authority_version,
                    },
                    "epistemic_class": revision.epistemic_class,
                    "as_of": revision.as_of.isoformat(),
                    "valid_until": (
                        revision.valid_until.isoformat()
                        if revision.valid_until is not None
                        else None
                    ),
                    "evidence": evidence_by_revision.get(revision.id, []),
                    "contradiction_refs": contradiction_refs_by_revision.get(str(revision.id), []),
                }
            )
        # Slice 1B: the articles section, beside claims. A resolve always
        # carries a query and has no anchors or lens, so the section applies
        # whenever the per-org flag is on. The article rerank shares the
        # read's one deadline; claims are not token-budgeted here, so the
        # article cap is the returned-item cap over bounded excerpts.
        article_items: list[dict[str, Any]] = []
        articles_omitted = 0
        article_judge_block: dict[str, Any] | None = None
        if articles_flag:
            article_candidates = recall_article_candidates(
                organization_id=context.organization_id,
                query=query,
            )
            article_order, article_judge_block = _judge_order_for(
                context,
                query=query,
                candidates=[candidate.as_rerank_candidate() for candidate in article_candidates],
                enabled=judge_flag,
                deadline=judge_deadline,
            )
            if article_order is not None:
                article_candidates = [article_candidates[index] for index in article_order]
            article_items, _article_tokens, articles_omitted = select_articles(
                article_candidates,
                max_context_tokens=MAX_CONTEXT_TOKENS,
                tokens_used_by_claims=0,
            )
        result = {"claims": claims}
        if articles_flag:
            result["articles"] = article_items
            result["articles_omitted"] = articles_omitted
        row = _record_result(
            context,
            bind_access_grants=True,
            operation="resolve",
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=len(claims),
            metadata={
                "query_hash": _sha256(query),
                "limit": int(limit),
                "judge": merge_article_judge_block(judge_block, article_judge_block),
            },
        )
    return _with_receipt(result, row)


def browse_accepted(
    context: KnowledgeRequestContext,
    *,
    query: str = "",
    object_types: Sequence[str] = (),
    limit: int = 100,
) -> dict[str, Any]:
    """Return the authorized whole-brain projection with an immutable read receipt.

    This is the operator-facing counterpart to ``resolve_accepted``. An empty
    query intentionally means "show the whole organization brain"; agent
    context still uses ``operational_context`` and its Context Profile lens.
    """

    _validate_context(context, write=False)
    normalized_query = str(query or "").strip().lower()
    if len(normalized_query) > 512:
        raise KnowledgeServiceError("query exceeds the 512-character limit")
    if not 1 <= int(limit) <= 100:
        raise KnowledgeServiceError("limit must be between 1 and 100")
    normalized_types = tuple(
        _normalize(value, "object_type", max_length=120) for value in object_types
    )
    request_hash = _request_hash(
        "browse_accepted", normalized_query, sorted(normalized_types), int(limit)
    )
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        replay = _existing_replay(
            context,
            operation="browse_accepted",
            request_hash=request_hash,
            bind_access_grants=True,
        )
        if replay is not None:
            return _with_receipt(*replay)
        relationship_evidence_projection_ids = _evidence_only_projection_ids(
            _visible_relationship_queryset(context)
        )
        authorized_projections = (
            _authorized_projections(context)
            .filter(
                organization_id=context.organization_id,
                status=AcceptedKnowledgeProjection.Status.ACTIVE,
            )
            .exclude(id__in=relationship_evidence_projection_ids)
        )
        total_count = authorized_projections.count()
        projections = authorized_projections
        if normalized_types:
            projections = projections.filter(object_type__in=normalized_types)
        if normalized_query:
            projections = _ranked_recall_queryset(
                projections,
                normalized_query,
                deterministic_order=("object_type", "subject_ref", "publisher_key", "id"),
            )
        else:
            projections = projections.order_by("object_type", "subject_ref", "publisher_key", "id")
        selected: list[tuple[AcceptedKnowledgeProjection, AcceptedKnowledgeRevision]] = []
        for projection in projections[: int(limit)]:
            revision = _accepted_revision(projection)
            if revision is None:
                continue
            selected.append((projection, revision))
        contradiction_refs_by_revision = _authorized_current_contradiction_refs(
            context,
            [revision.id for _projection, revision in selected],
            as_of=timezone.now(),
        )
        evidence_by_revision = _evidence_rows_by_revision(
            [revision for _projection, revision in selected],
            include_locator=True,
        )
        claims: list[dict[str, Any]] = []
        for projection, revision in selected:
            payload = revision.payload
            text = _accepted_claim_text(payload, claim_type=revision.claim_type)
            claims.append(
                {
                    "claim_id": str(revision.id),
                    "projection_id": str(projection.id),
                    "object_type": projection.object_type,
                    "subject_ref": projection.subject_ref,
                    "text": str(text)[:4000],
                    "authority": {
                        "key": revision.authority_key,
                        "type": revision.authority_type,
                        "version": revision.authority_version,
                    },
                    "epistemic_class": revision.epistemic_class,
                    "revision_number": revision.revision_number,
                    "anchor_refs": normalize_anchor_refs(revision.anchor_refs),
                    "context_dimensions": normalize_context_dimensions(revision.context_dimensions),
                    "payload": payload,
                    "derivation": dict(revision.derivation or {}),
                    "supersedes_revision_id": (
                        str(revision.supersedes_revision_id)
                        if revision.supersedes_revision_id
                        else None
                    ),
                    "as_of": revision.as_of.isoformat(),
                    "valid_until": (
                        revision.valid_until.isoformat()
                        if revision.valid_until is not None
                        else None
                    ),
                    "evidence": evidence_by_revision.get(revision.id, []),
                    "contradiction_refs": contradiction_refs_by_revision.get(str(revision.id), []),
                }
            )
        result = {"claims": claims, "total_count": total_count}
        row = _record_result(
            context,
            bind_access_grants=True,
            operation="browse_accepted",
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=len(claims),
            metadata={
                "query_hash": _sha256(normalized_query),
                "limit": int(limit),
                "consumer_surface": "organization_knowledge_workspace",
            },
        )
    return _with_receipt(result, row)


def reject_candidate(
    context: KnowledgeRequestContext,
    *,
    candidate_id: str | uuid.UUID,
    reason: str,
    idempotency_key: str,
) -> dict[str, Any]:
    """Record a durable, non-activating human rejection receipt."""

    _validate_context(context, write=True)
    try:
        candidate_uuid = uuid.UUID(str(candidate_id))
    except (TypeError, ValueError) as exc:
        raise KnowledgeNotFound("candidate not found") from exc
    normalized_reason = _normalize(reason, "reason", max_length=1000)
    normalized_key = _normalize(
        idempotency_key,
        "idempotency_key",
        max_length=255,
    )
    request_hash = _request_hash(
        "reject_candidate",
        str(candidate_uuid),
        normalized_reason,
        normalized_key,
    )
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        replay = _existing_replay(
            context,
            operation="reject_candidate",
            request_hash=request_hash,
        )
        if replay is not None:
            return _with_receipt(*replay)
        candidate = KnowledgeCandidate.all_objects.filter(
            organization_id=context.organization_id,
            id=candidate_uuid,
        ).first()
        if candidate is None:
            raise KnowledgeNotFound("candidate not found")
        if AcceptedKnowledgeRevision.all_objects.filter(
            organization_id=context.organization_id,
            candidate_id=candidate.id,
        ).exists():
            raise KnowledgeServiceError("accepted candidates cannot be rejected")
        result = {
            "candidate_id": str(candidate.id),
            "status": "rejected",
            "activates_knowledge": False,
        }
        row = _record_result(
            context,
            operation="reject_candidate",
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=1,
            target_revision_id=candidate.source_revision_id,
            metadata={
                "candidate_id": str(candidate.id),
                "decision_reason": normalized_reason,
                "idempotency_key_hash": _sha256(normalized_key),
                "consumer_surface": "organization_knowledge_workspace",
            },
        )
    return _with_receipt(result, row)


def evidence_accepted(
    context: KnowledgeRequestContext,
    *,
    claim_id: str | uuid.UUID,
) -> dict[str, Any]:
    _validate_context(context, write=False)
    try:
        claim_uuid = uuid.UUID(str(claim_id))
    except (TypeError, ValueError) as exc:
        raise KnowledgeNotFound("claim not found") from exc
    request_hash = _request_hash("evidence", str(claim_uuid))
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        replay = _existing_replay(
            context,
            operation="evidence",
            request_hash=request_hash,
            bind_access_grants=True,
        )
        if replay is not None:
            return _with_receipt(*replay)
        revision = (
            AcceptedKnowledgeRevision.all_objects.select_related("projection", "candidate")
            .filter(
                Q(projection__required_access_grants=[])
                | Q(projection__required_access_grants__contained_by=list(context.access_grants)),
                organization_id=context.organization_id,
                id=claim_uuid,
                projection__status=AcceptedKnowledgeProjection.Status.ACTIVE,
                projection__current_revision_id=claim_uuid,
            )
            .first()
        )
        if revision is None or not _accepted_revision_is_authorized(context, revision):
            raise KnowledgeNotFound("accepted claim not found")
        rows = _evidence_rows(revision)
        if not rows:
            raise KnowledgeNotFound("accepted claim evidence not found")
        result = {
            "claim_id": str(revision.id),
            "evidence_hash": revision.evidence_hash,
            "candidate_hash": revision.candidate_hash,
            "derivation_hash": revision.derivation_hash,
            "evidence": rows,
        }
        row = _record_result(
            context,
            bind_access_grants=True,
            operation="evidence",
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=len(rows),
            target_revision_id=revision.candidate.source_revision_id,
        )
    return _with_receipt(result, row)


def expand(
    context: KnowledgeRequestContext,
    *,
    projection_id: str | uuid.UUID,
    relationship_types: Sequence[str] = (),
    max_depth: int = 2,
    max_objects: int = 50,
) -> dict[str, Any]:
    """Deterministic accepted-only breadth-first graph expansion."""

    _validate_context(context, write=False)
    try:
        root = uuid.UUID(str(projection_id))
    except (TypeError, ValueError) as exc:
        raise KnowledgeNotFound("accepted projection not found") from exc
    if not 0 <= int(max_depth) <= MAX_EXPANSION_DEPTH:
        raise KnowledgeServiceError("max_depth exceeds the platform limit")
    if not 1 <= int(max_objects) <= MAX_EXPANSION_OBJECTS:
        raise KnowledgeServiceError("max_objects exceeds the platform limit")
    rel_types = tuple(
        sorted(
            {_normalize(value, "relationship_type", max_length=120) for value in relationship_types}
        )
    )
    request_hash = _request_hash("expand", str(root), rel_types, int(max_depth), int(max_objects))
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        replay = _existing_replay(
            context,
            operation="expand",
            request_hash=request_hash,
            bind_access_grants=True,
        )
        if replay is not None:
            return _with_receipt(*replay)
        # The root lookup refuses (KnowledgeNotFound), so it reads the dependency
        # predicate live; the traversal below only lists and keeps the memo (#3619).
        root_row = (
            _authorized_projections(context, live=True)
            .filter(
                organization_id=context.organization_id,
                id=root,
                status=AcceptedKnowledgeProjection.Status.ACTIVE,
            )
            .first()
        )
        if root_row is None:
            raise KnowledgeNotFound("accepted projection not found")
        queue: deque[tuple[uuid.UUID, int]] = deque([(root, 0)])
        seen: set[uuid.UUID] = set()
        objects: list[dict[str, Any]] = []
        relationships: list[dict[str, Any]] = []
        relationship_evidence_by_id: dict[str, dict[str, Any]] = {}
        truncated = False
        while queue:
            current_id, depth = queue.popleft()
            if current_id in seen:
                continue
            if len(objects) >= max_objects:
                truncated = True
                break
            projection = (
                _authorized_projections(context)
                .filter(
                    organization_id=context.organization_id,
                    id=current_id,
                    status=AcceptedKnowledgeProjection.Status.ACTIVE,
                )
                .first()
            )
            if projection is None:
                continue
            revision = _accepted_revision(projection)
            if revision is None:
                continue
            seen.add(current_id)
            objects.append(
                {
                    "object_id": str(projection.id),
                    "object_type": projection.object_type,
                    "evidence": _evidence_rows(revision),
                }
            )
            if depth >= max_depth:
                continue
            edges = _visible_relationship_queryset(context).filter(source_projection_id=current_id)
            if rel_types:
                edges = edges.filter(relationship_type__in=rel_types)
            for edge in edges.order_by("relationship_type", "target_projection_id", "id"):
                relationships.append(
                    {
                        "source_projection_id": str(edge.source_projection_id),
                        "target_projection_id": str(edge.target_projection_id),
                        "relationship_type": edge.relationship_type,
                    }
                )
                if edge.target_projection_id not in seen:
                    queue.append((edge.target_projection_id, depth + 1))
        result = {
            "objects": objects,
            "relationships": relationships,
            "truncated": truncated,
        }
        row = _record_result(
            context,
            bind_access_grants=True,
            operation="expand",
            request_hash=request_hash,
            result=result,
            started=started,
            status=(
                KnowledgeAccessReceipt.Status.TRUNCATED
                if truncated
                else KnowledgeAccessReceipt.Status.SUCCEEDED
            ),
            object_count=len(objects),
            requested_budgets={
                "max_depth": max_depth,
                "max_objects": max_objects,
            },
            enforced_budgets={
                "max_depth": min(max_depth, MAX_EXPANSION_DEPTH),
                "max_objects": min(max_objects, MAX_EXPANSION_OBJECTS),
            },
            consumption={
                "depth": min(max_depth, len(seen)),
                "objects": len(objects),
            },
        )
    return _with_receipt(result, row)


def _positive_budget(
    budgets: Mapping[str, Any], key: str, default: int | float, maximum: int | float
) -> int | float:
    value = budgets.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise KnowledgeServiceError(f"{key} must be a positive number")
    return min(value, maximum)


def _nonnegative_budget(
    budgets: Mapping[str, Any], key: str, default: int | float, maximum: int | float
) -> int | float:
    value = budgets.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise KnowledgeServiceError(f"{key} must be a non-negative number")
    return min(value, maximum)


def _normalize_selection_lens(value: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate the trusted profile lens without importing the profile module."""

    if value in (None, {}):
        value = {
            "schema_version": "context-profile-lens.v1",
            "dimensions": {"include": {}, "exclude": {}, "inherit_unscoped": True},
            "sources": {"eligible": [], "required": [], "suppressed": [], "weights": {}},
            "conflicts": {
                "on_unresolved": "return_partial",
                "precedence": ["freshness", "weight"],
            },
        }
    if not isinstance(value, Mapping) or set(value) != {
        "schema_version",
        "dimensions",
        "sources",
        "conflicts",
    }:
        raise KnowledgeServiceError("selection_lens must be a closed profile lens")
    if value.get("schema_version") != "context-profile-lens.v1":
        raise KnowledgeServiceError("selection_lens has an unsupported schema version")

    dimensions = value.get("dimensions")
    if not isinstance(dimensions, Mapping) or set(dimensions) != {
        "include",
        "exclude",
        "inherit_unscoped",
    }:
        raise KnowledgeServiceError("selection_lens dimensions are invalid")
    if not isinstance(dimensions.get("inherit_unscoped"), bool):
        raise KnowledgeServiceError("selection_lens inherit_unscoped must be boolean")
    try:
        include = normalize_context_dimensions(dimensions.get("include"))
        exclude = normalize_context_dimensions(dimensions.get("exclude"))
    except ValidationError as exc:
        raise KnowledgeServiceError("selection_lens dimensions are invalid") from exc
    if any(set(values) & set(exclude.get(key, ())) for key, values in include.items()):
        raise KnowledgeServiceError("selection_lens includes and excludes the same dimension")

    sources = value.get("sources")
    if not isinstance(sources, Mapping) or set(sources) != {
        "eligible",
        "required",
        "suppressed",
        "weights",
    }:
        raise KnowledgeServiceError("selection_lens source rules are invalid")
    selector_prefixes = {"publisher", "authority", "claim_type", "source_type"}

    def normalize_selector(raw: Any) -> str:
        selector = str(raw or "").strip().lower()
        prefix, separator, identifier = selector.partition(":")
        if (
            separator != ":"
            or prefix not in selector_prefixes
            or not identifier
            or len(identifier) > 120
            or any(
                character not in "abcdefghijklmnopqrstuvwxyz0123456789_.-"
                for character in identifier
            )
        ):
            raise KnowledgeServiceError("selection_lens contains an invalid source selector")
        return f"{prefix}:{identifier}"

    source_lists: dict[str, list[str]] = {}
    for key in ("eligible", "required", "suppressed"):
        raw_items = sources.get(key)
        if (
            not isinstance(raw_items, list)
            or len(raw_items) > 100
            or any(not isinstance(item, str) for item in raw_items)
        ):
            raise KnowledgeServiceError("selection_lens source rules are invalid")
        source_lists[key] = sorted({normalize_selector(item) for item in raw_items})
    if set(source_lists["required"]) & set(source_lists["suppressed"]):
        raise KnowledgeServiceError("selection_lens requires a suppressed source")
    raw_weights = sources.get("weights")
    if not isinstance(raw_weights, Mapping) or len(raw_weights) > 100:
        raise KnowledgeServiceError("selection_lens source weights are invalid")
    weights: dict[str, float] = {}
    for raw_selector, raw_weight in raw_weights.items():
        if (
            isinstance(raw_weight, bool)
            or not isinstance(raw_weight, (int, float))
            or not 0 <= raw_weight <= 1
        ):
            raise KnowledgeServiceError("selection_lens source weights are invalid")
        weights[normalize_selector(raw_selector)] = float(raw_weight)

    conflicts = value.get("conflicts")
    if not isinstance(conflicts, Mapping) or set(conflicts) != {
        "on_unresolved",
        "precedence",
    }:
        raise KnowledgeServiceError("selection_lens conflict policy is invalid")
    on_unresolved = str(conflicts.get("on_unresolved") or "").strip()
    if on_unresolved not in {"return_partial", "deny", "interrupt_for_review"}:
        raise KnowledgeServiceError("selection_lens conflict policy is invalid")
    raw_precedence = conflicts.get("precedence")
    if (
        not isinstance(raw_precedence, list)
        or len(raw_precedence) > 100
        or any(not isinstance(item, str) for item in raw_precedence)
    ):
        raise KnowledgeServiceError("selection_lens conflict precedence is invalid")
    precedence: list[str] = []
    for raw_item in raw_precedence:
        item = str(raw_item or "").strip().lower()
        normalized = item if item in {"freshness", "weight"} else normalize_selector(item)
        if normalized not in precedence:
            precedence.append(normalized)
    return {
        "schema_version": "context-profile-lens.v1",
        "dimensions": {
            "include": include,
            "exclude": exclude,
            "inherit_unscoped": dimensions["inherit_unscoped"],
        },
        "sources": {**source_lists, "weights": dict(sorted(weights.items()))},
        "conflicts": {"on_unresolved": on_unresolved, "precedence": precedence},
    }


def _context_dimensions_selection(
    context_dimensions: Mapping[str, Any],
    *,
    subject_ref: str,
    anchor_ids: set[str],
    lens: Mapping[str, Any],
) -> tuple[bool, str, dict[str, list[str]]]:
    dimensions = normalize_context_dimensions(context_dimensions)
    profile_dimensions = lens["dimensions"]
    if not dimensions:
        if subject_ref in anchor_ids and profile_dimensions["inherit_unscoped"]:
            return True, "anchored_unscoped", {}
        return False, "unscoped_not_inherited", {}
    matched: dict[str, list[str]] = {}
    for key, values in dimensions.items():
        excluded = sorted(set(values) & set(profile_dimensions["exclude"].get(key, ())))
        if excluded:
            return False, f"excluded_dimension:{key}", {}
        selected = sorted(set(values) & set(profile_dimensions["include"].get(key, ())))
        if not selected:
            return False, f"dimension_mismatch:{key}", {}
        matched[key] = selected
    return True, "profile_dimension_match", matched


def _dimension_selection(
    revision: AcceptedKnowledgeRevision,
    *,
    subject_ref: str,
    anchor_ids: set[str],
    anchor_refs: set[str],
    lens: Mapping[str, Any],
) -> tuple[bool, str, dict[str, list[str]]]:
    revision_anchors = set(normalize_anchor_refs(revision.anchor_refs))
    specific_revision_anchors = {
        value for value in revision_anchors if not value.startswith("organization:")
    }
    specific_request_anchors = {
        value for value in anchor_refs if not value.startswith("organization:")
    }
    required_anchors = specific_revision_anchors or revision_anchors
    available_anchors = specific_request_anchors if specific_revision_anchors else anchor_refs
    if required_anchors and not required_anchors & available_anchors:
        return False, "entity_anchor_mismatch", {}
    if (
        required_anchors
        and not revision.context_dimensions
        and lens["dimensions"]["inherit_unscoped"]
    ):
        return True, "anchored_unscoped", {}
    return _context_dimensions_selection(
        revision.context_dimensions,
        subject_ref=subject_ref,
        anchor_ids=anchor_ids,
        lens=lens,
    )


def _source_selectors(
    projection: AcceptedKnowledgeProjection,
    revision: AcceptedKnowledgeRevision,
    evidence: Sequence[Mapping[str, Any]],
) -> set[str]:
    return {
        f"publisher:{revision.publisher_key.lower()}",
        f"authority:{revision.authority_key.lower()}",
        f"claim_type:{revision.claim_type.lower()}",
        *{
            f"source_type:{str(row.get('source_type') or '').strip().lower()}"
            for row in evidence
            if str(row.get("source_type") or "").strip()
        },
    }


def _source_selection(
    selectors: set[str], lens: Mapping[str, Any]
) -> tuple[bool, str, float, list[str]]:
    rules = lens["sources"]
    matched = sorted(selectors)
    suppressed = sorted(selectors & set(rules["suppressed"]))
    if suppressed:
        return False, f"suppressed_source:{suppressed[0]}", 0.0, matched
    eligible = set(rules["eligible"])
    if eligible and not selectors & eligible:
        return False, "source_not_eligible", 0.0, matched
    applied_weights = [
        weight for selector, weight in rules["weights"].items() if selector in selectors
    ]
    if any(weight == 0 for weight in applied_weights):
        return False, "source_weight_zero", 0.0, matched
    return True, "source_eligible", max(applied_weights, default=1.0), matched


def _conflict_score(record: Mapping[str, Any], precedence: Sequence[str]) -> tuple[Any, ...]:
    revision = record["revision"]
    selectors = record["source_selectors"]
    score: list[Any] = []
    for item in precedence:
        if item == "freshness":
            score.append(revision.as_of.timestamp())
        elif item == "weight":
            score.append(record["weight"])
        else:
            score.append(1 if item in selectors else 0)
    return tuple(score)


def _record_contradiction_refs(record: Mapping[str, Any]) -> tuple[str, ...]:
    """Return a caller-sanitized reference view when one was supplied."""

    refs = record.get("authorized_contradiction_refs")
    if refs is None:
        refs = record["revision"].contradiction_refs
    return tuple(str(value) for value in refs)


def _resolve_conflict_group(
    records: Sequence[Mapping[str, Any]],
    *,
    conflict_policy: Mapping[str, Any],
    subject_ref: str,
    claim_type: str,
) -> dict[str, Any]:
    """Apply one conflict policy to any accepted-record population.

    Root claims, lineage targets, and historical revisions all use this helper.
    That keeps conflict selection and its audit trail identical at every
    retrieval depth. A contradiction reference is itself a conflict signal,
    even when only one accepted record survived earlier filtering.

    Excluded rows name the excluded record's own subject. A one-record group
    is keyed by its ``subject_ref`` at every caller, so the group's subject
    names that record and the row carries it directly. A multi-record group
    can span subjects -- a conflict component may link records about
    different subjects -- so those rows read each record's projection.
    """

    records = list(records)
    if len(records) <= 1 and not any(_record_contradiction_refs(record) for record in records):
        return {
            "selected": records,
            "excluded": [],
            "contradictions": [],
            "unknowns": [],
            "denied": False,
            "handled_ids": set(),
        }
    if not any(_record_contradiction_refs(record) for record in records):
        return {
            "selected": records,
            "excluded": [],
            "contradictions": [],
            "unknowns": [],
            "denied": False,
            "handled_ids": set(),
        }

    handled_ids = {str(record["revision"].id) for record in records}
    if len(records) == 1:
        record = records[0]
        revision = record["revision"]
        disposition = conflict_policy["on_unresolved"]
        if disposition == "deny":
            return {
                "selected": [],
                "excluded": [
                    {
                        "projection_id": str(record["projection"].id),
                        "subject_ref": subject_ref,
                        "claim_id": str(revision.id),
                        "reason": "unresolved_conflict_denied",
                    }
                ],
                "contradictions": [],
                "unknowns": [f"{subject_ref}: unresolved {claim_type} conflict denied"],
                "denied": True,
                "handled_ids": handled_ids,
            }
        evidence_ids = sorted(evidence["evidence_id"] for evidence in record["citations"])
        if len(evidence_ids) >= 2:
            contradictions = [
                {
                    "field": claim_type,
                    "authorities": [
                        f"accepted:{revision.authority_key}",
                        *_record_contradiction_refs(record),
                    ][:2],
                    "evidence_ids": evidence_ids[:2],
                    "disposition": disposition,
                }
            ]
            unknowns: list[str] = []
        else:
            contradictions = []
            unknowns = [f"{subject_ref}: conflict lacks two citable sources"]
        return {
            "selected": records,
            "excluded": [],
            "contradictions": contradictions,
            "unknowns": unknowns,
            "denied": False,
            "handled_ids": handled_ids,
        }
    scored = [
        (_conflict_score(record, conflict_policy["precedence"]), record) for record in records
    ]
    winning_score = max((score for score, _record in scored), default=())
    winners = [record for score, record in scored if score == winning_score]
    losers = [record for score, record in scored if score != winning_score]
    excluded = [
        {
            "projection_id": str(record["projection"].id),
            "subject_ref": record["projection"].subject_ref,
            "claim_id": str(record["revision"].id),
            "reason": "conflict_precedence",
        }
        for record in losers
    ]
    if len(winners) <= 1:
        return {
            "selected": winners,
            "excluded": excluded,
            "contradictions": [],
            "unknowns": [],
            "denied": False,
            "handled_ids": handled_ids,
        }

    evidence_ids = sorted(
        {evidence["evidence_id"] for record in winners for evidence in record["citations"]}
    )
    disposition = conflict_policy["on_unresolved"]
    if disposition == "deny":
        excluded.extend(
            {
                "projection_id": str(record["projection"].id),
                "subject_ref": record["projection"].subject_ref,
                "claim_id": str(record["revision"].id),
                "reason": "unresolved_conflict_denied",
            }
            for record in winners
        )
        return {
            "selected": [],
            "excluded": excluded,
            "contradictions": [],
            "unknowns": [f"{subject_ref}: unresolved {claim_type} conflict denied"],
            "denied": True,
            "handled_ids": handled_ids,
        }
    if len(evidence_ids) >= 2:
        contradictions = [
            {
                "field": claim_type,
                "authorities": [
                    f"accepted:{record['revision'].authority_key}" for record in winners[:2]
                ],
                "evidence_ids": evidence_ids[:2],
                "disposition": disposition,
            }
        ]
        unknowns: list[str] = []
    else:
        contradictions = []
        unknowns = [f"{subject_ref}: conflict lacks two citable sources"]
    return {
        "selected": winners,
        "excluded": excluded,
        "contradictions": contradictions,
        "unknowns": unknowns,
        "denied": False,
        "handled_ids": handled_ids,
    }


def _workspace_projection_queryset(
    context: KnowledgeRequestContext,
    *,
    query: str,
):
    authorized_projection_ids = (
        _authorized_projections(context)
        .filter(
            organization_id=context.organization_id,
            status=AcceptedKnowledgeProjection.Status.ACTIVE,
        )
        .values_list("id", flat=True)
    )
    relationship_evidence_projection_ids = _evidence_only_projection_ids(
        _visible_relationship_queryset(context).filter(
            source_projection_id__in=authorized_projection_ids,
            target_projection_id__in=authorized_projection_ids,
        )
    )
    projections = (
        _authorized_projections(context)
        .filter(
            organization_id=context.organization_id,
            status=AcceptedKnowledgeProjection.Status.ACTIVE,
            current_revision_id__isnull=False,
        )
        .exclude(id__in=relationship_evidence_projection_ids)
        .exclude(
            current_revision_id__in=AcceptedKnowledgeRevision.all_objects.filter(
                organization_id=context.organization_id,
                claim_type__in=sorted(NON_KNOWLEDGE_CLAIM_TYPES),
            ).values("id")
        )
    )
    if query:
        return _ranked_recall_queryset(
            projections,
            query,
            deterministic_order=("subject_ref", "object_type", "publisher_key", "id"),
        )
    return projections.order_by("subject_ref", "object_type", "publisher_key", "id")


def operational_outcome_revisions(context: KnowledgeRequestContext):
    """Current authorized operational-outcome revisions (evidence, not knowledge)."""

    return AcceptedKnowledgeRevision.all_objects.filter(
        organization_id=context.organization_id,
        claim_type__in=sorted(OPERATIONAL_OUTCOME_CLAIM_TYPES),
        id__in=_authorized_projections(context)
        .filter(
            organization_id=context.organization_id,
            status=AcceptedKnowledgeProjection.Status.ACTIVE,
            current_revision_id__isnull=False,
        )
        .values("current_revision_id")
        .order_by(),
    )


def operational_outcome_aggregate(
    context: KnowledgeRequestContext,
    *,
    revisions=None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Bounded Ruling-3 aggregate of operational outcome claims.

    Counts per (claim type, provider/stage, operation, status) with first and
    last seen -- never per-event rows. Reads the same authorized projections
    as the workspace population, but only the operational claim types that the
    workspace population excludes. At most ``limit`` groups, busiest first.
    """

    if revisions is None:
        revisions = operational_outcome_revisions(context)
    rows = (
        revisions.annotate(
            _provider=Coalesce(
                KeyTextTransform("provider_key", "payload"),
                Value(""),
                output_field=TextField(),
            ),
            _operation=Coalesce(
                KeyTextTransform("operation", "payload"),
                KeyTextTransform("stage_key", "payload"),
                Value(""),
                output_field=TextField(),
            ),
            _status=Coalesce(
                KeyTextTransform("status", "payload"),
                Value(""),
                output_field=TextField(),
            ),
        )
        .values("claim_type", "_provider", "_operation", "_status")
        .annotate(
            count=Count("id"),
            first_seen=Min("as_of"),
            last_seen=Max("as_of"),
        )
        .order_by("-count", "claim_type", "_provider", "_operation", "_status")[:limit]
    )
    return [
        {
            "claim_type": row["claim_type"],
            "provider": row["_provider"],
            "operation": row["_operation"],
            "status": row["_status"],
            "count": int(row["count"]),
            "first_seen": row["first_seen"].isoformat() if row["first_seen"] else None,
            "last_seen": row["last_seen"].isoformat() if row["last_seen"] else None,
        }
        for row in rows
    ]


def _workspace_revision_set_hash(projections) -> str:
    """Hash lightweight current pointers without loading accepted payloads."""

    digest = hashlib.sha256()
    for projection_id, revision_id in projections.values_list("id", "current_revision_id").iterator(
        chunk_size=2_000
    ):
        digest.update(f"{projection_id}:{revision_id}\n".encode("ascii"))
    return digest.hexdigest()


def _workspace_evidence_by_revision(
    revisions: Sequence[AcceptedKnowledgeRevision],
) -> dict[uuid.UUID, list[dict[str, Any]]]:
    if not revisions:
        return {}
    from .reflection_dependencies import candidate_source_ids

    sources = candidate_source_ids(revision.candidate for revision in revisions)
    source_to_accepted = {}
    for revision in revisions:
        for source_id in sources[revision.candidate_id]:
            source_to_accepted.setdefault(source_id, []).append(revision.id)
    source_revision_ids = set(source_to_accepted)
    rows = {revision.id: [] for revision in revisions}
    evidence_rows = (
        KnowledgeEvidence.all_objects.filter(
            organization_id=revisions[0].organization_id,
            revision_id__in=source_revision_ids,
        )
        .select_related("revision")
        .only(
            "id",
            "revision_id",
            "revision__payload",
            "source_type",
            "source_ref",
            "observed_at",
            "locator",
        )
        .order_by("revision_id", "observed_at", "id")
    )
    for evidence in evidence_rows:
        for accepted_id in source_to_accepted[evidence.revision_id]:
            rows[accepted_id].append(_workspace_evidence_row(evidence))
    return rows


def _workspace_evidence_row(evidence: KnowledgeEvidence) -> dict[str, Any]:
    """Serialize one citation through the closed, user-readable evidence contract."""

    row: dict[str, Any] = {
        "evidence_id": str(evidence.id),
        "source_type": evidence.source_type,
        "source_ref": evidence.source_ref,
        "observed_at": evidence.observed_at.isoformat(),
        "locator": dict(evidence.locator or {}),
        "excerpt": None,
        "open_label": None,
        "open_href": None,
    }
    if evidence.source_type == "interaction_record_evidence":
        payload = evidence.revision.payload if evidence.revision_id else {}
        excerpt = payload.get("evidence") if isinstance(payload, Mapping) else None
        if isinstance(excerpt, Mapping):
            text = str(excerpt.get("quote") or "").strip()
            speaker = str(excerpt.get("speaker") or "").strip()
            start = excerpt.get("start")
            end = excerpt.get("end")
            if (
                text
                and speaker
                and isinstance(start, int)
                and not isinstance(start, bool)
                and isinstance(end, int)
                and not isinstance(end, bool)
                and 0 <= start < end
                and end - start == len(text)
            ):
                row["excerpt"] = {
                    "text": text[:4000],
                    "speaker": speaker[:200],
                    "start": start,
                    "end": end,
                }
    elif evidence.source_type in {"research_record_evidence", "research_outcome_evidence"}:
        row["open_label"] = "Open Research"
        row["open_href"] = "/research/tables"
    elif evidence.source_type in {"crm_record_evidence", "integration_outcome_evidence"}:
        row["open_label"] = "Open Integrations"
        row["open_href"] = "/command-center/integrations"
    return row


def _accepted_revision_is_authorized(
    context: KnowledgeRequestContext,
    revision: AcceptedKnowledgeRevision,
    *,
    projection: AcceptedKnowledgeProjection | None = None,
) -> bool:
    from .reflection_dependencies import candidate_inputs_available

    if not candidate_inputs_available(context, revision.candidate):
        return False
    effective_projection = projection or revision.projection
    granted = set(context.access_grants)
    current_required = set(effective_projection.required_access_grants or ())
    if not current_required <= granted:
        return False
    if effective_projection.current_revision_id == revision.id:
        return True
    historical_policy = revision.access_policy
    historical_required = set(
        historical_policy.required_grants if historical_policy is not None else ()
    )
    return historical_required <= granted


def _evidence_only_projection_ids(relationships):
    """Projections that only serve as the evidence of a relationship, so a read does not list them as claims of their own.

    A revision cited as the evidence of an edge is shown with that edge, not twice. An ENDPOINT of the edge is different: it is a
    first-class object, and a page whose own revision is the evidence of its link (every wiki link is evidenced by the page that
    holds it) is still the claim its text says. Excluding it would hide every page that links to another page from every read.
    """

    return (
        relationships.order_by()
        .filter(evidence_revision__isnull=False)
        .exclude(evidence_revision__projection_id=F("source_projection_id"))
        .exclude(evidence_revision__projection_id=F("target_projection_id"))
        .values_list("evidence_revision__projection_id", flat=True)
    )


def _visible_relationship_queryset(
    context: KnowledgeRequestContext,
    *,
    now: datetime | None = None,
):
    """Return edges whose current endpoints and evidence remain usable now."""

    from .reflection_dependencies import unavailable_candidate_id_list

    observed_at = _parse_observed_at(now or timezone.now())
    unavailable = unavailable_candidate_id_list(context)
    current_source = (
        AcceptedKnowledgeRevision.all_objects.order_by()
        .exclude(
            candidate_id__in=unavailable,
        )
        .filter(
            organization_id=context.organization_id,
            id=OuterRef("source_projection__current_revision_id"),
        )
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=observed_at))
    )
    current_target = (
        AcceptedKnowledgeRevision.all_objects.order_by()
        .exclude(
            candidate_id__in=unavailable,
        )
        .filter(
            organization_id=context.organization_id,
            id=OuterRef("target_projection__current_revision_id"),
        )
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=observed_at))
    )
    grants = list(context.access_grants)
    evidence_visible = Q(evidence_revision__isnull=True) | (
        Q(
            evidence_revision__projection__status=AcceptedKnowledgeProjection.Status.ACTIVE,
            evidence_revision_id=F("evidence_revision__projection__current_revision_id"),
        )
        & (
            Q(evidence_revision__projection__required_access_grants=[])
            | Q(evidence_revision__projection__required_access_grants__contained_by=grants)
        )
        & (
            Q(evidence_revision__valid_until__isnull=True)
            | Q(evidence_revision__valid_until__gt=observed_at)
        )
    )
    return (
        AcceptedKnowledgeRelationship.all_objects.filter(
            organization_id=context.organization_id,
            source_projection__status=AcceptedKnowledgeProjection.Status.ACTIVE,
            target_projection__status=AcceptedKnowledgeProjection.Status.ACTIVE,
        )
        .filter(
            Q(source_projection__required_access_grants=[])
            | Q(source_projection__required_access_grants__contained_by=grants)
        )
        .filter(
            Q(target_projection__required_access_grants=[])
            | Q(target_projection__required_access_grants__contained_by=grants)
        )
        .filter(evidence_visible)
        .exclude(evidence_revision__candidate_id__in=unavailable)
        .annotate(
            _source_revision_visible=Exists(current_source),
            _target_revision_visible=Exists(current_target),
        )
        .filter(_source_revision_visible=True, _target_revision_visible=True)
    )


#: Proposal copy model, byte-identical to the closed UI model in PR #1864
#: (KnowledgeWorkspace.tsx: CANDIDATE_PROPOSAL_LABELS, candidateProposalKind,
#: candidateProposalHeadline). Presentation only: no stored truth changes.
_PROPOSAL_KIND_LABELS: dict[str, str] = {
    "wiki_correction": "Correction to a wiki page claim",
    "correction": "Correction to current knowledge",
    "new_knowledge": "Proposed new knowledge",
}
_WIKI_CORRECTION_CLAIM_TYPE = "wiki_correction"
_CLAIM_DISPLAY_KEYS = ("text", "title", "name", "summary", "value")


def _proposal_kind(claim_type: Any, *, correcting_current: bool) -> str:
    """Mirror PR #1864 candidateProposalKind.

    Only ``wiki_correction`` is a claim_type key; ``correction`` and
    ``new_knowledge`` are derived from the row's current_claim presence and are
    never matched from claim_type.
    """

    if str(claim_type or "").strip() == _WIKI_CORRECTION_CLAIM_TYPE:
        return "wiki_correction"
    return "correction" if correcting_current else "new_knowledge"


def _claim_display_text(payload: Any, *, claim_type: str = "") -> str:
    """The payload's own wording, or a typed interpretation's statement.

    A registered fact family (Research per-field facts and their links) has no
    ``text``: the meaning is its predicate, value, unit and pinned definition,
    so the interpretation's statement is returned before any display-ish key.
    In particular a company's display name is never rendered as the assertion.
    """

    interpretation = interpret_claim_payload(payload, claim_type=claim_type)
    if interpretation is not None:
        return str(interpretation["statement"])[:4000]
    if isinstance(payload, Mapping):
        for key in _CLAIM_DISPLAY_KEYS:
            value = payload.get(key)
            if isinstance(value, (str, int, float)) and str(value).strip():
                return str(value).strip()[:4000]
    return ""


def _claim_type_label(claim_type: Any) -> str:
    raw = str(claim_type or "").strip()
    if not raw:
        return "Knowledge claim"
    text = raw.replace("_", " ").replace("-", " ").strip()
    return text[:1].upper() + text[1:]


def _proposal_claim_text(
    payload: Any, *, claim_type: str = "", correcting_current: bool = False
) -> str:
    """Proposal headline text, mirroring PR #1864 candidateProposalHeadline."""

    kind = _proposal_kind(claim_type, correcting_current=correcting_current)
    if kind == "wiki_correction":
        return _PROPOSAL_KIND_LABELS["wiki_correction"]
    return _claim_display_text(payload, claim_type=claim_type) or _PROPOSAL_KIND_LABELS[kind]


def _accepted_claim_text(payload: Any, *, claim_type: str = "") -> str:
    """Accepted-claim wording kept; known governed outcomes projected to human text.

    Verbatim-rendered fields must keep payload wording when present (PR #1864's
    browse/graph/lineage/audit/compare consumers render this text literally), so
    the fallback substitutes only when the projection carries no wording: wiki
    corrections keep their approved kind label, every other claim type gets
    humanized claim-type text. Never the old generic placeholder and never a raw
    snake_case key or JSON dump.

    One exact known schema is the exception: a ``governed_action_outcome`` claim
    whose payload declares ``schema_version == "governed_action_outcome.v1"`` is
    projected to the readable label/status/scalar-detail text the workspace and
    detail projections already used, so no public accepted-claim read path
    returns the writer's raw ``action_key@version`` identity or its Result JSON.
    Any other claim type, and any governed payload that does not match that
    exact schema, keeps the verbatim wording.
    """

    normalized_claim_type = str(claim_type or "").strip()
    if (
        normalized_claim_type == "governed_action_outcome"
        and isinstance(payload, Mapping)
        and payload.get("schema_version") == "governed_action_outcome.v1"
    ):
        label = _workspace_action_label(str(payload.get("action_key") or ""))
        status = str(payload.get("status") or "").strip().lower()
        status_label = (
            "completed successfully" if status == "succeeded" else status.replace("_", " ")
        )
        preview = payload.get("result_preview")
        facts: list[str] = []
        if isinstance(preview, Mapping):
            for key in ("summary", "message", "outcome", "status", "name", "count", "total"):
                value = preview.get(key)
                if isinstance(value, (str, int, float, bool)) and str(value).strip():
                    facts.append(f"{key.replace('_', ' ').title()}: {value}")
        result = f"{label} {status_label or 'completed'}."
        return f"{result} Result: {'; '.join(facts)[:800]}" if facts else result
    text = _claim_display_text(payload, claim_type=normalized_claim_type)
    if text:
        return text
    if normalized_claim_type == _WIKI_CORRECTION_CLAIM_TYPE:
        return _PROPOSAL_KIND_LABELS["wiki_correction"]
    return _claim_type_label(claim_type)


def _workspace_claim_text(payload: Any, *, claim_type: str = "") -> str:
    return _accepted_claim_text(payload, claim_type=claim_type)


def _workspace_revision_text(revision: AcceptedKnowledgeRevision) -> str:
    """Delegate the shared accepted-claim projection for one stored revision.

    A known ``governed_action_outcome.v1`` payload is humanized by
    ``_accepted_claim_text``; every other claim type keeps its wording. The
    workspace and detail behavior is unchanged because the formatting now lives
    in the one shared helper.
    """

    return _accepted_claim_text(revision.payload, claim_type=revision.claim_type)


def _workspace_action_label(action_key: str) -> str:
    """Return a short display label from the registered action identity shape."""

    parts = str(action_key or "").strip().split(".")
    if len(parts) >= 2:
        module_key, capability_key = parts[-3:-1] if len(parts) >= 3 else ("", parts[-2])
        words = [word for word in capability_key.split("_") if word]
        module_prefix = module_key.split("_", 1)[0]
        if words and module_prefix and words[0] == module_prefix:
            words.pop(0)
        if words and words[-1] == "versioning":
            words[-1] = "version"
        if words:
            return " ".join(words).title()
    return "Governed action"


def _authorized_current_contradiction_refs(
    context: KnowledgeRequestContext,
    source_revision_ids,
    *,
    as_of: datetime,
) -> dict[str, list[str]]:
    """Resolve public UUID references against the complete authorized current scope."""

    # BOUND TENANT (routed-access-binds slice 8): both revision reads below
    # are routed org-scoped statements, and the ``visible_target_ids`` set
    # comprehension evaluates the second one inside this frame. See
    # services._bound_tenant_read.
    with _bound_tenant_read(context.organization_id):
        referencing_rows = list(
            AcceptedKnowledgeRevision.all_objects.filter(
                organization_id=context.organization_id,
                id__in=source_revision_ids,
            )
            .exclude(contradiction_refs=[])
            .values_list("id", "contradiction_refs")
        )
        parsed_rows: list[tuple[str, list[str]]] = []
        referenced_ids: set[uuid.UUID] = set()
        for revision_uuid, raw_refs in referencing_rows:
            refs: list[str] = []
            for raw_ref in raw_refs or ():
                try:
                    parsed = uuid.UUID(str(raw_ref))
                except (TypeError, ValueError):
                    # Accepted-publication v1 exposes only revision UUIDs. Legacy
                    # authority labels remain persisted for runtime compatibility,
                    # but are not an authorized user-facing reference contract.
                    continue
                refs.append(str(parsed))
                referenced_ids.add(parsed)
            parsed_rows.append((str(revision_uuid), refs))
        authorized_current_ids = _workspace_projection_queryset(
            context, query=""
        ).values_list("current_revision_id", flat=True)
        visible_target_ids = {
            str(value)
            for value in AcceptedKnowledgeRevision.all_objects.filter(
                organization_id=context.organization_id,
                id__in=referenced_ids,
            )
            .filter(id__in=authorized_current_ids)
            .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=as_of))
            .values_list("id", flat=True)
        }
        return {
            revision_id: sorted({ref for ref in refs if ref in visible_target_ids})
            for revision_id, refs in parsed_rows
        }


def _workspace_claim_payload(
    projection: AcceptedKnowledgeProjection,
    revision: AcceptedKnowledgeRevision,
    evidence: Sequence[Mapping[str, Any]],
    *,
    include_provenance: bool = False,
    contradiction_refs: Sequence[str] = (),
) -> dict[str, Any]:
    payload = revision.payload
    result = {
        "claim_id": str(revision.id),
        "claim_type": revision.claim_type,
        "projection_id": str(projection.id),
        "object_type": projection.object_type,
        "subject_ref": projection.subject_ref,
        "text": _workspace_revision_text(revision),
        "authority": {
            "key": revision.authority_key,
            "type": revision.authority_type,
            "version": revision.authority_version,
        },
        "epistemic_class": revision.epistemic_class,
        "revision_number": revision.revision_number,
        "anchor_refs": normalize_anchor_refs(revision.anchor_refs),
        "context_dimensions": normalize_context_dimensions(revision.context_dimensions),
        "payload": payload,
        "derivation": dict(revision.derivation or {}),
        "supersedes_revision_id": (
            str(revision.supersedes_revision_id) if revision.supersedes_revision_id else None
        ),
        "as_of": revision.as_of.isoformat(),
        "valid_until": (
            revision.valid_until.isoformat() if revision.valid_until is not None else None
        ),
        "evidence": [dict(row) for row in evidence],
        "contradiction_refs": list(contradiction_refs),
    }
    if include_provenance:
        admission = dict(revision.admission_receipt or {})
        manifest = dict(revision.derivation_manifest or {})
        result["provenance"] = {
            "candidate_id": str(revision.candidate_id),
            "candidate_hash": revision.candidate_hash,
            "payload_hash": revision.payload_hash,
            "evidence_hash": revision.evidence_hash,
            "derivation_hash": revision.derivation_hash,
            "publisher": {
                "key": revision.publisher_key,
                "version": revision.publisher_version,
            },
            "authority": {
                "key": revision.authority_key,
                "type": revision.authority_type,
                "version": revision.authority_version,
            },
            "approval_receipt_ref": revision.approval_receipt_ref,
            "admission": {
                key: admission[key]
                for key in (
                    "status",
                    "publisher_key",
                    "claim_type",
                    "risk_class",
                    "authority_key",
                    "authority_type",
                    "approval_receipt_ref",
                )
                if key in admission
            },
            "derivation_manifest": {
                key: manifest[key] for key in sorted(_DERIVATION_MANIFEST_KEYS) if key in manifest
            },
            "derivation_manifest_hash": revision.derivation_manifest_hash,
            "access_policy_ref": projection.access_policy_ref,
            "access_policy_hash": revision.access_policy_hash,
            "effective_at": revision.effective_at.isoformat(),
            "as_of": revision.as_of.isoformat(),
            "valid_until": (
                revision.valid_until.isoformat() if revision.valid_until is not None else None
            ),
            "contradiction_refs": list(contradiction_refs),
            "supersedes_revision_id": (
                str(revision.supersedes_revision_id) if revision.supersedes_revision_id else None
            ),
        }
    return result


def _workspace_claims_for_entries(
    context: KnowledgeRequestContext,
    entries: Sequence[Mapping[str, Any]],
    *,
    include_provenance: bool = False,
) -> list[dict[str, Any]]:
    revision_ids = [entry["claim_id"] for entry in entries]
    revisions = list(
        AcceptedKnowledgeRevision.all_objects.filter(
            organization_id=context.organization_id,
            id__in=revision_ids,
        ).select_related("candidate", "access_policy", "projection")
    )
    revision_by_id = {str(revision.id): revision for revision in revisions}
    evidence_by_revision = _workspace_evidence_by_revision(revisions)
    contradiction_refs_by_revision = _authorized_current_contradiction_refs(
        context,
        revision_ids,
        as_of=timezone.now(),
    )
    claims: list[dict[str, Any]] = []
    for entry in entries:
        revision = revision_by_id.get(str(entry["claim_id"]))
        if revision is None or not _accepted_revision_is_authorized(
            context, revision, projection=revision.projection
        ):
            continue
        claims.append(
            _workspace_claim_payload(
                revision.projection,
                revision,
                evidence_by_revision.get(revision.id, ()),
                include_provenance=include_provenance,
                contradiction_refs=contradiction_refs_by_revision.get(str(revision.id), ()),
            )
        )
    return claims


def _accepted_outcome_lineage(
    context: KnowledgeRequestContext,
    *,
    target_projection: AcceptedKnowledgeProjection,
    edges: Sequence[AcceptedKnowledgeRelationship],
    endpoint_revisions: Mapping[uuid.UUID, AcceptedKnowledgeRevision],
) -> list[dict[str, Any]]:
    """Return verified, current action outcome chains for one accepted claim."""

    candidates: list[
        tuple[
            AcceptedKnowledgeRelationship,
            AcceptedKnowledgeRevision,
            AcceptedKnowledgeRevision,
            Mapping[str, Any],
            Mapping[str, Any],
            uuid.UUID,
        ]
    ] = []
    observation_ids: set[uuid.UUID] = set()
    for edge in edges:
        if (
            edge.relationship_type != "action_informed_by_claim"
            or edge.target_projection_id != target_projection.id
            or edge.evidence_revision is None
        ):
            continue
        source_revision = endpoint_revisions.get(edge.source_projection.current_revision_id)
        target_revision = endpoint_revisions.get(edge.target_projection.current_revision_id)
        relation_payload = edge.evidence_revision.payload
        outcome_payload = source_revision.payload if source_revision is not None else None
        if (
            source_revision is None
            or target_revision is None
            or source_revision.claim_type != "governed_action_outcome"
            or edge.evidence_revision.claim_type != "action_informed_by_claim"
            or not isinstance(relation_payload, Mapping)
            or not isinstance(outcome_payload, Mapping)
            or str(relation_payload.get("informed_by_claim_id") or "") != str(target_revision.id)
        ):
            continue
        action_ref = str(relation_payload.get("capability_receipt_id") or "").strip()
        context_ref = str(relation_payload.get("context_receipt_id") or "").strip()
        try:
            observation_id = uuid.UUID(str(outcome_payload.get("outcome_observation_id") or ""))
        except (TypeError, ValueError):
            continue
        if (
            not action_ref
            or not context_ref
            or action_ref != str(outcome_payload.get("capability_receipt_id") or "").strip()
            or context_ref != str(outcome_payload.get("context_receipt_id") or "").strip()
        ):
            continue
        candidates.append(
            (
                edge,
                source_revision,
                target_revision,
                relation_payload,
                outcome_payload,
                observation_id,
            )
        )
        observation_ids.add(observation_id)

    observations = {
        row.id: row
        for row in KnowledgeOutcomeObservation.all_objects.filter(
            organization_id=context.organization_id,
            id__in=observation_ids,
            activates_knowledge=False,
        )
    }
    outcome_evidence = _workspace_evidence_by_revision(
        [source_revision for _edge, source_revision, *_rest in candidates]
    )
    effect_entries = effect_entries_by_observation_ids(
        organization_id=context.organization_id,
        observation_ids=observation_ids,
        using=current_tenant_db_alias(),
    )
    rows: list[dict[str, Any]] = []
    for (
        edge,
        source_revision,
        _target_revision,
        relation_payload,
        outcome_payload,
        observation_id,
    ) in candidates:
        observation = observations.get(observation_id)
        action_ref = str(relation_payload.get("capability_receipt_id") or "").strip()
        context_ref = str(relation_payload.get("context_receipt_id") or "").strip()
        if (
            observation is None
            or observation.action_receipt_ref != action_ref
            or observation.context_receipt_ref != context_ref
            or observation.authoritative_outcome_ref != action_ref
        ):
            continue
        execution = observation.execution if isinstance(observation.execution, Mapping) else {}
        action_key = str(outcome_payload.get("action_key") or "").strip()
        module_name = str(execution.get("module_key") or "").replace("_", " ").strip()
        effect_entry = effect_entries.get(observation_id)
        effect_block: dict[str, Any] | None = None
        if effect_entry is not None:
            effect_block = effect_citation_row(effect_entry)
            # Binding condition (b): effect/status/mode/label are sourced from
            # the same outcome payload the frozen ``action`` dict reads below,
            # so the two projections cannot diverge.
            effect_block["label"] = _workspace_action_label(action_key)
            effect_block["effect"] = str(outcome_payload.get("effect") or "")
            effect_block["status"] = str(outcome_payload.get("status") or "")
            effect_block["mode"] = str(outcome_payload.get("mode") or "")
        rows.append(
            {
                "relationship_id": str(edge.id),
                "outcome_claim": {
                    "claim_id": str(source_revision.id),
                    "projection_id": str(source_revision.projection_id),
                    "text": _workspace_revision_text(source_revision),
                    "occurred_at": observation.occurred_at.isoformat(),
                    "authority": {
                        "key": source_revision.authority_key,
                        "type": source_revision.authority_type,
                        "version": source_revision.authority_version,
                    },
                },
                "observation": {
                    "observation_id": str(observation.id),
                    "kind": observation.observation_kind,
                    "occurred_at": observation.occurred_at.isoformat(),
                    "observed_at": (
                        observation.observed_at.isoformat()
                        if observation.observed_at is not None
                        else None
                    ),
                    "authoritative_source": {
                        "ledger": observation.authoritative_ledger,
                        "outcome_ref": observation.authoritative_outcome_ref,
                    },
                    "execution": {
                        "type": str(execution.get("execution_type") or ""),
                        "label": module_name.title() if module_name else "Governed action",
                        "run_ref": str(execution.get("run_ref") or ""),
                        "step_ref": str(execution.get("step_ref") or ""),
                    },
                },
                "action": {
                    "label": _workspace_action_label(action_key),
                    "status": str(outcome_payload.get("status") or ""),
                    "effect": str(outcome_payload.get("effect") or ""),
                    "mode": str(outcome_payload.get("mode") or ""),
                    "receipt_ref": action_ref,
                },
                "effect": effect_block,
                "context": {"receipt_ref": context_ref},
                "evidence": outcome_evidence.get(source_revision.id, []),
                "owner_action": None,
            }
        )
    return rows


def _workspace_selected_profile(
    context: KnowledgeRequestContext,
    *,
    query: str,
    selection_lens: Mapping[str, Any],
) -> dict[str, Any]:
    """Apply one profile to every authorized current revision before paging.

    Exact source and conflict selection needs evidence from the full accepted
    population. The scan therefore streams bounded batches and retains only
    stable IDs, sort keys, and selector facts; full claim payloads and evidence
    are fetched only for the returned page.
    """

    lens = _normalize_selection_lens(selection_lens)
    projections = _workspace_projection_queryset(context, query=query)
    considered_count = projections.count()
    revision_set_hash = _workspace_revision_set_hash(projections)
    anchor_ids: set[str] = set()
    anchor_refs: set[str] = set()
    for object_type, subject_ref in projections.values_list("object_type", "subject_ref").iterator(
        chunk_size=2_000
    ):
        anchor_ids.add(subject_ref)
        anchor_refs.add(f"{object_type}:{subject_ref}".lower())

    selected: list[dict[str, Any]] = []
    excluded_count = 0
    excluded_sample: list[dict[str, Any]] = []
    excluded_reasons: Counter[str] = Counter()
    selected_source_selectors: set[str] = set()
    denied = False
    has_unknowns = False

    def add_excluded(row: Mapping[str, Any]) -> None:
        nonlocal excluded_count
        excluded_count += 1
        reason = str(row.get("reason") or "not_selected")
        excluded_reasons[reason] += 1
        if len(excluded_sample) < 100:
            excluded_sample.append(dict(row))

    def process(rows: Sequence[AcceptedKnowledgeProjection]) -> None:
        nonlocal denied, has_unknowns
        if not rows:
            return
        revision_ids = [row.current_revision_id for row in rows]
        revisions = list(
            AcceptedKnowledgeRevision.all_objects.filter(
                organization_id=context.organization_id,
                id__in=revision_ids,
            ).select_related("candidate", "access_policy")
        )
        revision_by_id = {revision.id: revision for revision in revisions}
        evidence_by_revision = _workspace_evidence_by_revision(revisions)
        eligible: list[dict[str, Any]] = []
        for projection in rows:
            revision = revision_by_id.get(projection.current_revision_id)
            if revision is None or not _accepted_revision_is_authorized(
                context, revision, projection=projection
            ):
                add_excluded(
                    {
                        "projection_id": str(projection.id),
                        "subject_ref": projection.subject_ref,
                        "reason": "missing_or_inaccessible_accepted_revision",
                    }
                )
                continue
            dimension_allowed, dimension_reason, matched_dimensions = _dimension_selection(
                revision,
                subject_ref=projection.subject_ref,
                anchor_ids=anchor_ids,
                anchor_refs=anchor_refs,
                lens=lens,
            )
            if not dimension_allowed:
                add_excluded(
                    {
                        "projection_id": str(projection.id),
                        "subject_ref": projection.subject_ref,
                        "claim_id": str(revision.id),
                        "reason": dimension_reason,
                    }
                )
                continue
            if revision.epistemic_class not in _WORKSPACE_EPISTEMIC_CLASSES:
                add_excluded(
                    {
                        "projection_id": str(projection.id),
                        "subject_ref": projection.subject_ref,
                        "claim_id": str(revision.id),
                        "reason": "epistemic_class_excluded",
                    }
                )
                continue
            citations = evidence_by_revision.get(revision.id, [])
            source_selectors = _source_selectors(projection, revision, citations)
            source_allowed, source_reason, weight, matched_sources = _source_selection(
                source_selectors, lens
            )
            if not source_allowed:
                add_excluded(
                    {
                        "projection_id": str(projection.id),
                        "subject_ref": projection.subject_ref,
                        "claim_id": str(revision.id),
                        "reason": source_reason,
                    }
                )
                continue
            eligible.append(
                {
                    "projection": projection,
                    "revision": revision,
                    "citations": citations,
                    "weight": weight,
                    "source_selectors": source_selectors,
                    "matched_sources": matched_sources,
                    "matched_dimensions": matched_dimensions,
                    "dimension_reason": dimension_reason,
                }
            )

        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for record in eligible:
            groups.setdefault(
                (record["projection"].subject_ref, record["revision"].claim_type), []
            ).append(record)
        for (subject_ref, claim_type), records in sorted(groups.items()):
            resolution = _resolve_conflict_group(
                records,
                conflict_policy=lens["conflicts"],
                subject_ref=subject_ref,
                claim_type=claim_type,
            )
            for row in resolution["excluded"]:
                add_excluded(row)
            denied = denied or bool(resolution["denied"])
            has_unknowns = has_unknowns or bool(resolution["unknowns"])
            for record in resolution["selected"]:
                projection = record["projection"]
                revision = record["revision"]
                matched_sources = list(record["matched_sources"])
                selected_source_selectors.update(matched_sources)
                selected.append(
                    {
                        "projection_id": str(projection.id),
                        "claim_id": str(revision.id),
                        "object_type": projection.object_type,
                        "subject_ref": projection.subject_ref,
                        "publisher_key": projection.publisher_key,
                        "matched_source_selectors": matched_sources,
                    }
                )

    iterator = iter(projections.iterator(chunk_size=_WORKSPACE_SELECTION_BATCH_SIZE))
    carry: list[AcceptedKnowledgeProjection] = []
    while True:
        batch = list(islice(iterator, _WORKSPACE_SELECTION_BATCH_SIZE))
        exhausted = not batch
        rows = [*carry, *batch]
        carry = []
        if not rows:
            break
        if not exhausted:
            trailing_subject = rows[-1].subject_ref
            split_at = len(rows)
            while split_at and rows[split_at - 1].subject_ref == trailing_subject:
                split_at -= 1
            carry = rows[split_at:]
            rows = rows[:split_at]
        process(rows)
        if exhausted:
            break

    missing_required_sources = sorted(set(lens["sources"]["required"]) - selected_source_selectors)
    if missing_required_sources:
        for row in selected:
            add_excluded(
                {
                    "projection_id": row["projection_id"],
                    "subject_ref": row["subject_ref"],
                    "claim_id": row["claim_id"],
                    "reason": "required_source_missing",
                }
            )
        selected = []
        denied = True

    selected.sort(
        key=lambda row: (
            row["object_type"],
            row["subject_ref"],
            row["publisher_key"],
            row["projection_id"],
        )
    )
    lens_hash = _sha256(lens)
    selection_hash = _sha256(
        {
            "lens_hash": lens_hash,
            "included_claim_ids": [row["claim_id"] for row in selected],
            "excluded_count": excluded_count,
            "excluded_reason_counts": dict(sorted(excluded_reasons.items())),
            "missing_required_sources": missing_required_sources,
        }
    )
    return {
        "entries": selected,
        "considered_count": considered_count,
        "excluded_count": excluded_count,
        "excluded": excluded_sample,
        "excluded_reason_counts": dict(sorted(excluded_reasons.items())),
        "missing_required_sources": missing_required_sources,
        "lens_hash": lens_hash,
        "selection_hash": selection_hash,
        "revision_set_hash": revision_set_hash,
        "status": (
            "denied"
            if denied and not selected
            else "partial" if has_unknowns or excluded_count else "complete"
        ),
    }


def _workspace_cursor_scope(
    context: KnowledgeRequestContext,
    *,
    query: str,
    page_size: int,
    binding: Mapping[str, Any],
) -> str:
    return _sha256(
        {
            "organization_id": str(context.organization_id),
            "actor_id": context.actor_id,
            "permission_scope": list(context.permission_scope),
            "access_grants": list(context.access_grants),
            "query": query,
            "page_size": page_size,
            "binding": dict(binding),
        }
    )


def _workspace_cursor_offset(
    cursor: str,
    *,
    scope_hash: str,
    revision_set_hash: str,
    selection_hash: str,
    result_count: int,
) -> int:
    if not cursor:
        return 0
    try:
        payload = signing.loads(cursor, salt=_WORKSPACE_CURSOR_SALT)
    except signing.BadSignature as exc:
        raise KnowledgeServiceError("invalid knowledge cursor") from exc
    if (
        not isinstance(payload, Mapping)
        or payload.get("version") != 1
        or payload.get("scope_hash") != scope_hash
    ):
        raise KnowledgeServiceError("knowledge cursor does not match this request")
    if (
        payload.get("revision_set_hash") != revision_set_hash
        or payload.get("selection_hash") != selection_hash
    ):
        raise KnowledgeCursorStale(
            "knowledge cursor no longer matches current accepted knowledge; restart from the first page"
        )
    offset = payload.get("offset")
    if (
        isinstance(offset, bool)
        or not isinstance(offset, int)
        or offset < 0
        or offset > result_count
    ):
        raise KnowledgeServiceError("invalid knowledge cursor")
    return offset


def _workspace_next_cursor(
    *,
    offset: int,
    scope_hash: str,
    revision_set_hash: str,
    selection_hash: str,
) -> str:
    # PONYTAIL: selection and revision fingerprints require a complete streamed scan,
    # and deep pages use an in-memory offset. Replace this with a persisted/keyset
    # selection index when measured tenant populations make either path too slow.
    return signing.dumps(
        {
            "version": 1,
            "offset": offset,
            "scope_hash": scope_hash,
            "revision_set_hash": revision_set_hash,
            "selection_hash": selection_hash,
        },
        salt=_WORKSPACE_CURSOR_SALT,
        compress=True,
    )


def browse_accepted_page(
    context: KnowledgeRequestContext,
    *,
    query: str = "",
    page_size: int = 100,
    cursor: str = "",
    selection_lens: Mapping[str, Any] | None = None,
    profile_binding: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Page the complete authorized operator population after profile selection."""

    _validate_context(context, write=False)
    normalized_query = str(query or "").strip().lower()
    if len(normalized_query) > 512:
        raise KnowledgeServiceError("query exceeds the 512-character limit")
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 100:
        raise KnowledgeServiceError("page_size must be between 1 and 100")
    binding = dict(profile_binding or {})
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        projections = _workspace_projection_queryset(context, query=normalized_query)
        if selection_lens is None:
            revision_set_hash = _workspace_revision_set_hash(projections)
            selection_hash = revision_set_hash
            result_count = projections.count()
            selection_result = {
                "considered_count": result_count,
                "excluded_count": 0,
                "excluded": [],
                "excluded_reason_counts": {},
                "missing_required_sources": [],
                "lens_hash": "",
                "selection_hash": selection_hash,
                "revision_set_hash": revision_set_hash,
                "status": "complete",
            }
            entry_source = None
        else:
            selection_result = _workspace_selected_profile(
                context,
                query=normalized_query,
                selection_lens=selection_lens,
            )
            revision_set_hash = selection_result["revision_set_hash"]
            selection_hash = selection_result["selection_hash"]
            result_count = len(selection_result["entries"])
            entry_source = selection_result["entries"]
        scope_hash = _workspace_cursor_scope(
            context,
            query=normalized_query,
            page_size=page_size,
            binding={
                **binding,
                "lens_hash": selection_result["lens_hash"],
            },
        )
        offset = _workspace_cursor_offset(
            str(cursor or ""),
            scope_hash=scope_hash,
            revision_set_hash=revision_set_hash,
            selection_hash=selection_hash,
            result_count=result_count,
        )
        end = min(result_count, offset + page_size)
        if entry_source is None:
            page_projections = list(
                projections.annotate(
                    # Action records are never knowledge-map nodes; ordering
                    # them last keeps every map page full of real knowledge
                    # instead of an alphabetical run of action outcomes.
                    is_effect_record=Case(
                        When(object_type__in=EFFECT_RECORD_OBJECT_TYPES, then=Value(1)),
                        default=Value(0),
                        output_field=IntegerField(),
                    )
                ).order_by(
                    "is_effect_record", "object_type", "subject_ref", "publisher_key", "id"
                )[offset:end]
            )
            entries = [
                {
                    "projection_id": str(projection.id),
                    "claim_id": str(projection.current_revision_id),
                }
                for projection in page_projections
            ]
        else:
            entries = list(entry_source[offset:end])
        claims = _workspace_claims_for_entries(context, entries)
        page_claim_ids = [claim["claim_id"] for claim in claims]
        has_more = end < result_count
        next_cursor = (
            _workspace_next_cursor(
                offset=end,
                scope_hash=scope_hash,
                revision_set_hash=revision_set_hash,
                selection_hash=selection_hash,
            )
            if has_more
            else ""
        )
        selection = {
            "mode": "profile" if selection_lens is not None else "whole_brain",
            "status": selection_result["status"],
            "included_count": result_count,
            "excluded_count": selection_result["excluded_count"],
            "included_claim_ids": page_claim_ids,
            "page_claim_ids": page_claim_ids,
            "excluded": selection_result["excluded"],
            "excluded_reason_counts": selection_result["excluded_reason_counts"],
            "missing_required_sources": selection_result["missing_required_sources"],
            "selection_hash": selection_hash,
            "lens_hash": selection_result["lens_hash"],
        }
        result = {
            "claims": claims,
            "selection": selection,
            "pagination": {
                "count": result_count,
                "returned_count": len(claims),
                "page_size": page_size,
                "has_more": has_more,
                "next_cursor": next_cursor,
            },
        }
        request_hash = _request_hash(
            "browse_accepted_page",
            normalized_query,
            page_size,
            str(cursor or ""),
            binding,
            selection_hash,
        )
        receipt = _record_result(
            context,
            operation="browse_accepted_page",
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=len(claims),
            metadata={
                "consumer_surface": "organization_knowledge_workspace",
                "selection_hash": selection_hash,
                "profile_binding": binding,
            },
        )
    response = _with_receipt(result, receipt)
    response["selection"]["receipt"] = _receipt_ref(receipt)
    return response


def compare_accepted_profiles(
    context: KnowledgeRequestContext,
    *,
    left_lens: Mapping[str, Any],
    right_lens: Mapping[str, Any],
    left_profile: Mapping[str, Any],
    right_profile: Mapping[str, Any],
    partition: str,
    page_size: int = 72,
    cursor: str = "",
) -> dict[str, Any]:
    """Compare exact complete profile selections, then page one chosen partition."""

    _validate_context(context, write=False)
    if partition not in {"shared", "left_only", "right_only"}:
        raise KnowledgeServiceError("partition must be shared, left_only, or right_only")
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 100:
        raise KnowledgeServiceError("page_size must be between 1 and 100")
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        left = _workspace_selected_profile(context, query="", selection_lens=left_lens)
        right = _workspace_selected_profile(context, query="", selection_lens=right_lens)
        left_by_id = {row["claim_id"]: row for row in left["entries"]}
        right_by_id = {row["claim_id"]: row for row in right["entries"]}
        left_ids = set(left_by_id)
        right_ids = set(right_by_id)
        partition_ids = {
            "shared": left_ids & right_ids,
            "left_only": left_ids - right_ids,
            "right_only": right_ids - left_ids,
        }
        source = right_by_id if partition == "right_only" else left_by_id
        entries = [source[claim_id] for claim_id in partition_ids[partition]]
        entries.sort(
            key=lambda row: (
                row["object_type"],
                row["subject_ref"],
                row["publisher_key"],
                row["projection_id"],
            )
        )
        comparison_revision_hash = _sha256([left["revision_set_hash"], right["revision_set_hash"]])
        comparison_selection_hash = _sha256(
            [left["selection_hash"], right["selection_hash"], partition]
        )
        scope_hash = _workspace_cursor_scope(
            context,
            query="",
            page_size=page_size,
            binding={
                "operation": "compare_context_profiles",
                "left": dict(left_profile),
                "right": dict(right_profile),
                "partition": partition,
            },
        )
        offset = _workspace_cursor_offset(
            str(cursor or ""),
            scope_hash=scope_hash,
            revision_set_hash=comparison_revision_hash,
            selection_hash=comparison_selection_hash,
            result_count=len(entries),
        )
        end = min(len(entries), offset + page_size)
        claims = _workspace_claims_for_entries(context, entries[offset:end])
        has_more = end < len(entries)
        next_cursor = (
            _workspace_next_cursor(
                offset=end,
                scope_hash=scope_hash,
                revision_set_hash=comparison_revision_hash,
                selection_hash=comparison_selection_hash,
            )
            if has_more
            else ""
        )

        def record_selection(side: str, selected: Mapping[str, Any]):
            selection_result = {
                "included_count": len(selected["entries"]),
                "excluded_count": selected["excluded_count"],
                "selection_hash": selected["selection_hash"],
                "lens_hash": selected["lens_hash"],
            }
            selection_context = replace(
                context,
                request_id=f"{context.request_id}:{side}",
            )
            return _record_result(
                selection_context,
                operation="compare_profile_selection",
                request_hash=_request_hash(
                    "compare_profile_selection",
                    side,
                    selected["selection_hash"],
                ),
                result=selection_result,
                started=started,
                object_count=len(selected["entries"]),
                metadata={
                    "consumer_surface": "organization_knowledge_workspace",
                    "comparison_side": side,
                },
            )

        left_receipt = record_selection("left", left)
        right_receipt = record_selection("right", right)
        result = {
            "mode": "profile_comparison",
            "profiles": {"left": dict(left_profile), "right": dict(right_profile)},
            "selections": {
                "left": {
                    "included_count": len(left["entries"]),
                    "excluded_count": left["excluded_count"],
                    "selection_hash": left["selection_hash"],
                    "lens_hash": left["lens_hash"],
                    "receipt": _receipt_ref(left_receipt),
                },
                "right": {
                    "included_count": len(right["entries"]),
                    "excluded_count": right["excluded_count"],
                    "selection_hash": right["selection_hash"],
                    "lens_hash": right["lens_hash"],
                    "receipt": _receipt_ref(right_receipt),
                },
            },
            "counts": {
                "shared": len(left_ids & right_ids),
                "left_only": len(left_ids - right_ids),
                "right_only": len(right_ids - left_ids),
                "union": len(left_ids | right_ids),
            },
            "partition": partition,
            "claims": claims,
            "pagination": {
                "count": len(entries),
                "returned_count": len(claims),
                "page_size": page_size,
                "has_more": has_more,
                "next_cursor": next_cursor,
            },
        }
        comparison_receipt = _record_result(
            context,
            operation="compare_context_profiles",
            request_hash=_request_hash(
                "compare_context_profiles",
                dict(left_profile),
                dict(right_profile),
                partition,
                page_size,
                str(cursor or ""),
                comparison_selection_hash,
            ),
            result=result,
            started=started,
            object_count=len(claims),
            metadata={"consumer_surface": "organization_knowledge_workspace"},
        )
    return _with_receipt(result, comparison_receipt)


def _conflict_components(visible_refs: Mapping[str, Sequence[str]]) -> list[list[str]]:
    adjacency: dict[str, set[str]] = {}
    for revision_id, refs in visible_refs.items():
        for ref in refs:
            adjacency.setdefault(revision_id, set())
            adjacency.setdefault(ref, set())
            adjacency[revision_id].add(ref)
            adjacency[ref].add(revision_id)
    components: list[list[str]] = []
    seen: set[str] = set()
    for revision_id in sorted(adjacency):
        if revision_id in seen or not adjacency[revision_id]:
            continue
        stack = [revision_id]
        component: set[str] = set()
        while stack:
            current_id = stack.pop()
            if current_id in component:
                continue
            component.add(current_id)
            stack.extend(adjacency[current_id] - component)
        seen.update(component)
        if len(component) > 1:
            components.append(sorted(component))
    components.sort(key=lambda ids: tuple(ids))
    return components


def _operational_conflict_groups(
    records: Sequence[Mapping[str, Any]],
) -> list[tuple[str, str, list[Mapping[str, Any]]]]:
    """Group bounded operational records by explicit conflict, then subject."""

    by_revision_id = {str(record["revision"].id): record for record in records}
    visible_refs = {
        revision_id: _record_contradiction_refs(record)
        for revision_id, record in by_revision_id.items()
    }
    grouped: list[tuple[str, str, list[Mapping[str, Any]]]] = []
    assigned: set[str] = set()
    for component in _conflict_components(visible_refs):
        component_records = [
            by_revision_id[revision_id]
            for revision_id in component
            if revision_id in by_revision_id
        ]
        if not component_records:
            continue
        component_records.sort(key=lambda record: str(record["revision"].id))
        assigned.update(str(record["revision"].id) for record in component_records)
        subjects = sorted({record["projection"].subject_ref for record in component_records})
        claim_types = sorted({record["revision"].claim_type for record in component_records})
        grouped.append(
            (
                subjects[0],
                claim_types[0] if len(claim_types) == 1 else "accepted_knowledge",
                component_records,
            )
        )

    remaining: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for revision_id, record in by_revision_id.items():
        if revision_id in assigned:
            continue
        remaining.setdefault(
            (
                record["projection"].object_type,
                record["projection"].subject_ref,
                record["revision"].claim_type,
            ),
            [],
        ).append(record)
    for (_object_type, subject_ref, claim_type), group_records in sorted(remaining.items()):
        grouped.append((subject_ref, claim_type, group_records))
    return grouped


def accepted_workspace_summary(
    context: KnowledgeRequestContext,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return exact counts for the caller's complete authorized active scope.

    Unit-honest so a header count reconciles with what it counts:
    ``accepted_count`` is accepted claims -- the unit the workspace claim
    listing pages -- and ``page_count`` is governed wiki pages -- the unit
    the wiki index lists. Each count is computed from the same population as
    its own listing, so neither can drift from what the caller sees.

    ``page_count`` reads the serving snapshot the wiki index reads, so it
    always reconciles with the page list. Before the first snapshot build no
    pages are serving: the workspace listing is snapshot-free, so a missing
    snapshot is an empty page set (0), never a failed read. The snapshot and
    its page count are read inside this summary's own bound transaction, so
    the count adds no second organization bind to the workspace browse.
    """

    from .wiki import _index_node_count, _serving_snapshot

    _validate_context(context, write=False)
    now = _parse_observed_at(now or timezone.now())
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        projections = _workspace_projection_queryset(context, query="")
        current_revision_ids = projections.values_list("current_revision_id", flat=True)
        visible_refs = _authorized_current_contradiction_refs(
            context,
            current_revision_ids,
            as_of=now,
        )
        conflict_components = _conflict_components(visible_refs)
        # ONE statement for the three revision counts over the same population:
        # three filtered re-queries of the same id set cost three statements on
        # every workspace load and return the same numbers.
        revision_counts = AcceptedKnowledgeRevision.all_objects.filter(
            organization_id=context.organization_id,
            id__in=current_revision_ids,
        ).aggregate(
            newest_as_of=Max("as_of"),
            learned_this_week=Count("id", filter=Q(as_of__gte=now - timedelta(days=7))),
            stale_count=Count("id", filter=Q(valid_until__lte=now)),
        )
        newest_as_of = revision_counts["newest_as_of"]
        serving_snapshot = _serving_snapshot(context, using=knowledge_alias)
        page_count = (
            _index_node_count(context, serving_snapshot, using=knowledge_alias)
            if serving_snapshot is not None
            else 0
        )
        return {
            "accepted_count": projections.count(),
            "page_count": page_count,
            "learned_this_week": int(revision_counts["learned_this_week"] or 0),
            "contested_count": len(
                {revision_id for group in conflict_components for revision_id in group}
            ),
            "stale_count": int(revision_counts["stale_count"] or 0),
            "newest_as_of": newest_as_of.isoformat() if newest_as_of else None,
        }


def browse_conflicts_page(
    context: KnowledgeRequestContext,
    *,
    page_size: int = 100,
    cursor: str = "",
) -> dict[str, Any]:
    """Page exact unresolved conflicts over the authorized current population."""

    _validate_context(context, write=False)
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 100:
        raise KnowledgeServiceError("page_size must be between 1 and 100")
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        projections = _workspace_projection_queryset(context, query="")
        current_revision_ids = projections.values_list("current_revision_id", flat=True)
        visible_refs = _authorized_current_contradiction_refs(
            context,
            current_revision_ids,
            as_of=timezone.now(),
        )
        components = _conflict_components(visible_refs)
        revision_set_hash = _workspace_revision_set_hash(
            _workspace_projection_queryset(context, query="")
        )
        selection_hash = _sha256(components)
        scope_hash = _workspace_cursor_scope(
            context,
            query="",
            page_size=page_size,
            binding={"mode": "conflicts"},
        )
        offset = _workspace_cursor_offset(
            cursor,
            scope_hash=scope_hash,
            revision_set_hash=revision_set_hash,
            selection_hash=selection_hash,
            result_count=len(components),
        )
        page_components = components[offset : offset + page_size]
        page_revision_ids = [item for group in page_components for item in group]
        page_revisions = list(
            AcceptedKnowledgeRevision.all_objects.filter(
                organization_id=context.organization_id,
                id__in=page_revision_ids,
            ).select_related("candidate", "access_policy", "projection")
        )
        current_by_id = {str(row.id): row for row in page_revisions}
        evidence_by_revision = _workspace_evidence_by_revision(page_revisions)
        conflicts = []
        for component in page_components:
            component_revisions = [current_by_id[item] for item in component]
            claims = [
                _workspace_claim_payload(
                    revision.projection,
                    revision,
                    evidence_by_revision.get(revision.id, ()),
                    contradiction_refs=visible_refs.get(str(revision.id), ()),
                )
                for revision in component_revisions
            ]
            conflicts.append(
                {
                    "id": _sha256(component),
                    "claim_type": component_revisions[0].claim_type,
                    "subject_ref": component_revisions[0].projection.subject_ref,
                    "claims": claims,
                    "evidence": [
                        evidence for claim in claims for evidence in claim.get("evidence", [])
                    ],
                    "allowed_actions": ["correct", "retract"],
                }
            )
        next_offset = offset + len(page_components)
        has_more = next_offset < len(components)
        result = {
            "conflicts": conflicts,
            "pagination": {
                "count": len(components),
                "returned_count": len(conflicts),
                "page_size": page_size,
                "has_more": has_more,
                "next_cursor": (
                    _workspace_next_cursor(
                        offset=next_offset,
                        scope_hash=scope_hash,
                        revision_set_hash=revision_set_hash,
                        selection_hash=selection_hash,
                    )
                    if has_more
                    else ""
                ),
            },
        }
        receipt = _record_result(
            context,
            operation="browse_conflicts",
            request_hash=_request_hash("browse_conflicts", page_size, cursor),
            result=result,
            started=started,
            object_count=len(conflicts),
            metadata={"consumer_surface": "organization_knowledge_workspace"},
        )
    return _with_receipt(result, receipt)


def accepted_claim_review_detail(
    context: KnowledgeRequestContext,
    *,
    claim_id: str | uuid.UUID,
) -> dict[str, Any]:
    """Return an authorized immutable audit view for an active or withdrawn claim."""

    _validate_context(context, write=False)
    try:
        claim_uuid = uuid.UUID(str(claim_id))
    except (TypeError, ValueError) as exc:
        raise KnowledgeNotFound("accepted claim review not found") from exc
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        requested = (
            AcceptedKnowledgeRevision.all_objects.select_related(
                "candidate", "access_policy", "projection"
            )
            .filter(organization_id=context.organization_id, id=claim_uuid)
            .first()
        )
        if requested is None:
            raise KnowledgeNotFound("accepted claim review not found")
        projection = requested.projection
        if not _accepted_revision_is_authorized(context, requested, projection=projection):
            raise KnowledgeNotFound("accepted claim review not found")
        current = (
            AcceptedKnowledgeRevision.all_objects.select_related(
                "candidate", "access_policy", "projection"
            )
            .filter(
                organization_id=context.organization_id,
                projection_id=projection.id,
                id=projection.current_revision_id,
            )
            .first()
        )
        if current is None or not _accepted_revision_is_authorized(
            context, current, projection=projection
        ):
            raise KnowledgeNotFound("accepted claim review not found")
        history = [
            row
            for row in AcceptedKnowledgeRevision.all_objects.filter(
                organization_id=context.organization_id,
                projection_id=projection.id,
            )
            .select_related("candidate", "access_policy", "projection")
            .order_by("-revision_number")
            if _accepted_revision_is_authorized(context, row, projection=projection)
        ]
        evidence_by_revision = _workspace_evidence_by_revision(history)
        contradiction_refs_by_revision = _authorized_current_contradiction_refs(
            context,
            [current.id],
            as_of=timezone.now(),
        )
        revision_payload = _workspace_claim_payload(
            projection,
            current,
            evidence_by_revision.get(current.id, ()),
            include_provenance=True,
            contradiction_refs=contradiction_refs_by_revision.get(str(current.id), ()),
        )
        history_payload = [
            {
                "revision_id": str(row.id),
                "revision_number": row.revision_number,
                "text": _workspace_revision_text(row),
                "as_of": row.as_of.isoformat(),
                "created_at": row.created_at.isoformat(),
                "evidence": evidence_by_revision.get(row.id, []),
            }
            for row in history
        ]
        is_active = projection.status == AcceptedKnowledgeProjection.Status.ACTIVE
        authority = knowledge_registry.authorities.get(current.authority_key)
        withdrawal = None
        if not is_active:
            retraction = (
                AcceptedKnowledgeRetraction.all_objects.filter(
                    organization_id=context.organization_id,
                    projection_id=projection.id,
                )
                .order_by("-created_at")
                .first()
            )
            invalidation = (
                AcceptedKnowledgeInvalidation.all_objects.select_related("tombstone")
                .filter(
                    organization_id=context.organization_id,
                    revision_id=current.id,
                )
                .order_by("-created_at")
                .first()
            )
            if retraction is not None:
                reason = retraction.reason
                authority_key = retraction.authority_key
                authority_receipt_ref = retraction.authority_receipt_ref
                withdrawal_created_at = retraction.created_at
            elif invalidation is not None:
                reason = invalidation.reason
                authority_key = "source_tombstone"
                authority_receipt_ref = str(invalidation.tombstone_id)
                withdrawal_created_at = invalidation.created_at
            else:
                raise KnowledgeNotFound("accepted claim review not found")
            effect_receipt = (
                KnowledgeAccessReceipt.all_objects.filter(
                    organization_id=context.organization_id,
                    operation="retract_accepted",
                    result_payload__accepted_revision_id=str(current.id),
                )
                .order_by("created_at")
                .first()
            )
            withdrawal = {
                "reason": reason,
                "authority_key": authority_key,
                "authority_receipt_ref": authority_receipt_ref,
                "receipt_id": (str(effect_receipt.id) if effect_receipt is not None else ""),
                "created_at": withdrawal_created_at.isoformat(),
            }
        result = {
            "requested_claim_id": str(requested.id),
            "projection_id": str(projection.id),
            "status": projection.status,
            "active": is_active,
            "revision": revision_payload,
            "history": history_payload,
            "withdrawal": withdrawal,
            "allowed_actions": (
                ["retract"]
                if (
                    is_active
                    and authority is not None
                    and authority.authority_type == "deterministic_policy"
                )
                else []
            ),
        }
        receipt = _record_result(
            context,
            operation="accepted_claim_review_detail",
            request_hash=_request_hash("accepted_claim_review_detail", str(requested.id)),
            result=result,
            started=started,
            object_count=1,
            target_revision_id=current.candidate.source_revision_id,
            metadata={"consumer_surface": "organization_knowledge_workspace"},
        )
    return _with_receipt(result, receipt)


def accepted_claim_detail(
    context: KnowledgeRequestContext,
    *,
    claim_id: str | uuid.UUID,
) -> dict[str, Any]:
    """Resolve an authorized current or superseded claim link to current detail."""

    _validate_context(context, write=False)
    try:
        claim_uuid = uuid.UUID(str(claim_id))
    except (TypeError, ValueError) as exc:
        raise KnowledgeNotFound("accepted claim not found") from exc
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        requested = (
            AcceptedKnowledgeRevision.all_objects.select_related(
                "candidate", "access_policy", "projection"
            )
            .filter(organization_id=context.organization_id, id=claim_uuid)
            .first()
        )
        if requested is None or not _accepted_revision_is_authorized(
            context, requested, projection=requested.projection
        ):
            raise KnowledgeNotFound("accepted claim not found")
        if (
            AcceptedKnowledgeInvalidation.all_objects.filter(
                organization_id=context.organization_id,
                revision_id=requested.id,
            ).exists()
            or AcceptedKnowledgeRetraction.all_objects.filter(
                organization_id=context.organization_id,
                revision_id=requested.id,
            ).exists()
        ):
            raise KnowledgeNotFound("accepted claim not found")
        projection = (
            _authorized_projections(context)
            .filter(
                organization_id=context.organization_id,
                id=requested.projection_id,
                status=AcceptedKnowledgeProjection.Status.ACTIVE,
            )
            .first()
        )
        if projection is None or not projection.current_revision_id:
            raise KnowledgeNotFound("accepted claim not found")
        current = (
            AcceptedKnowledgeRevision.all_objects.select_related(
                "candidate", "access_policy", "projection"
            )
            .filter(
                organization_id=context.organization_id,
                projection_id=projection.id,
                id=projection.current_revision_id,
            )
            .first()
        )
        if current is None or not _accepted_revision_is_authorized(
            context, current, projection=projection
        ):
            raise KnowledgeNotFound("accepted claim not found")

        history_revisions = list(
            AcceptedKnowledgeRevision.all_objects.filter(
                organization_id=context.organization_id,
                projection_id=projection.id,
            )
            .select_related("candidate", "access_policy", "projection")
            .order_by("-revision_number")
        )
        invalidated_ids = set(
            AcceptedKnowledgeInvalidation.all_objects.filter(
                organization_id=context.organization_id,
                revision__projection_id=projection.id,
            ).values_list("revision_id", flat=True)
        )
        retracted_ids = set(
            AcceptedKnowledgeRetraction.all_objects.filter(
                organization_id=context.organization_id,
                projection_id=projection.id,
            ).values_list("revision_id", flat=True)
        )
        visible_history = [
            revision
            for revision in history_revisions
            if revision.id not in invalidated_ids
            and _accepted_revision_is_authorized(context, revision)
        ]
        evidence_by_revision = _workspace_evidence_by_revision(visible_history)
        contradiction_refs_by_revision = _authorized_current_contradiction_refs(
            context,
            [current.id],
            as_of=timezone.now(),
        )
        claim = _workspace_claim_payload(
            projection,
            current,
            evidence_by_revision.get(current.id, ()),
            include_provenance=True,
            contradiction_refs=contradiction_refs_by_revision.get(str(current.id), ()),
        )
        claim["history"] = [
            {
                "revision_id": str(revision.id),
                "revision_number": revision.revision_number,
                "status": (
                    "current"
                    if revision.id == current.id
                    else "retracted" if revision.id in retracted_ids else "superseded"
                ),
                "text": _workspace_revision_text(revision),
                "as_of": revision.as_of.isoformat(),
                "valid_until": (
                    revision.valid_until.isoformat() if revision.valid_until is not None else None
                ),
                "created_at": revision.created_at.isoformat(),
                "evidence": evidence_by_revision.get(revision.id, []),
            }
            for revision in visible_history
        ]

        authorized_projection_ids = (
            _authorized_projections(context)
            .filter(
                organization_id=context.organization_id,
                status=AcceptedKnowledgeProjection.Status.ACTIVE,
            )
            .values_list("id", flat=True)
        )
        edges = list(
            _visible_relationship_queryset(context)
            .filter(
                Q(source_projection_id=projection.id) | Q(target_projection_id=projection.id),
                source_projection_id__in=authorized_projection_ids,
                target_projection_id__in=authorized_projection_ids,
            )
            .select_related(
                "source_projection",
                "target_projection",
                "evidence_revision__access_policy",
                "evidence_revision__projection",
            )
        )
        endpoint_revision_ids = {
            revision_id
            for edge in edges
            for revision_id in (
                edge.source_projection.current_revision_id,
                edge.target_projection.current_revision_id,
            )
            if revision_id
        }
        endpoint_revisions = {
            revision.id: revision
            for revision in AcceptedKnowledgeRevision.all_objects.filter(
                organization_id=context.organization_id,
                id__in=endpoint_revision_ids,
            ).select_related("access_policy", "projection", "candidate")
        }
        relationships: list[dict[str, Any]] = []
        for edge in edges:
            source_revision = endpoint_revisions.get(edge.source_projection.current_revision_id)
            target_revision = endpoint_revisions.get(edge.target_projection.current_revision_id)
            if (
                source_revision is None
                or target_revision is None
                or not _accepted_revision_is_authorized(
                    context, source_revision, projection=edge.source_projection
                )
                or not _accepted_revision_is_authorized(
                    context, target_revision, projection=edge.target_projection
                )
            ):
                continue
            relationships.append(
                {
                    "id": str(edge.id),
                    "source_projection_id": str(edge.source_projection_id),
                    "target_projection_id": str(edge.target_projection_id),
                    "relationship_type": edge.relationship_type,
                    "evidence_revision_id": (
                        str(edge.evidence_revision_id) if edge.evidence_revision_id else None
                    ),
                    "source": {
                        "claim_id": str(source_revision.id),
                        "object_type": edge.source_projection.object_type,
                        "subject_ref": edge.source_projection.subject_ref,
                        "text": _workspace_revision_text(source_revision),
                    },
                    "target": {
                        "claim_id": str(target_revision.id),
                        "object_type": edge.target_projection.object_type,
                        "subject_ref": edge.target_projection.subject_ref,
                    },
                }
            )
        outcome_lineage = _accepted_outcome_lineage(
            context,
            target_projection=projection,
            edges=edges,
            endpoint_revisions=endpoint_revisions,
        )
        result = {
            "requested_claim_id": str(requested.id),
            "requested_revision_status": (
                "current" if requested.id == current.id else "superseded"
            ),
            "claim": claim,
            "relationships": relationships,
            "outcome_lineage": outcome_lineage,
        }
        receipt = _record_result(
            context,
            operation="accepted_claim_detail",
            request_hash=_request_hash("accepted_claim_detail", str(requested.id)),
            result=result,
            started=started,
            object_count=1 + len(relationships) + len(outcome_lineage),
            target_revision_id=current.candidate.source_revision_id,
            metadata={"consumer_surface": "organization_knowledge_workspace"},
        )
    return _with_receipt(result, receipt)


# The knowledge workspace owns both drill-down routes named below. A version
# identity is only useful if a reader can open it, so every reference this
# surface hands out carries the destination that renders it -- and the link is
# built here, from the same identifiers the projection was assembled from,
# rather than left to a caller to reconstruct.
_KNOWLEDGE_WORKSPACE_PATH = "/command-center/knowledge"


def _knowledge_claim_href(claim_id: str) -> str:
    return f"{_KNOWLEDGE_WORKSPACE_PATH}?view=explore&claim={quote(str(claim_id), safe='')}"


def _knowledge_profile_href(slug: str) -> str:
    return f"{_KNOWLEDGE_WORKSPACE_PATH}?view=profiles&profile={quote(str(slug), safe='')}"


def _positive_revision(value: Any) -> int | None:
    """Return ``value`` as a positive integer revision, or ``None``.

    A version identity is only worth returning when it names an exact revision.
    A missing, blank or unparseable revision therefore yields no identity rather
    than a guessed default that a reader would take for the real one.
    """

    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = int(text)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 1 else None


def _brain_version_identity(
    context: KnowledgeRequestContext,
    *,
    using: str,
    profile_ref: str,
    profile_revision: Any,
) -> dict[str, Any]:
    """Resolve the bound Brain to an exact, organization-scoped identity.

    The organization is resolved through the tenant alias and the Brain through
    the provider-neutral lens boundary, so the answer is scoped to the calling
    organization by construction: another organization's profile can never be
    named, because the resolver is asked with this organization and only this
    one.

    Returns the explicit ``resolved: false`` refusal -- never a half-filled
    identity -- when no revision was bound, when the Context Profiles surface has
    not installed its resolver, or when the reference does not resolve here. The
    caller therefore either receives a name and a resolvable link, or is told
    plainly that there is no version to show.
    """

    from .context_profile_lenses import (
        context_profile_lens_resolver_available,
        resolve_context_profile_lens,
    )

    ref = str(profile_ref or "").strip()
    unresolved: dict[str, Any] = {"resolved": False, "ref": ref}
    revision = _positive_revision(profile_revision)
    if revision is None or not context_profile_lens_resolver_available():
        return unresolved
    from users.models import Organization

    organization = Organization.objects.using(using).filter(id=context.organization_id).first()
    if organization is None:
        return unresolved
    lens = resolve_context_profile_lens(organization, ref)
    if lens is None:
        return unresolved
    slug = str(lens.slug or "").strip()
    name = str(lens.name or "").strip()
    if not slug or not name:
        return unresolved
    current_revision = int(lens.revision)
    return {
        "resolved": True,
        "ref": ref,
        "revision": revision,
        "current_revision": current_revision,
        "is_current": current_revision == revision,
        "id": str(lens.id),
        "slug": slug,
        "name": name,
        "href": _knowledge_profile_href(slug),
    }


def _knowledge_version_identity(result: Mapping[str, Any]) -> dict[str, Any]:
    """Name the exact accepted revisions this projection was assembled from.

    Built from ``selection.included``, which already carries the projection and
    revision identifiers the retrieval pass actually used -- so the identity
    costs no additional read and cannot drift from the claims returned beside
    it. ``corpus_version`` hashes those same identifiers, giving a caller one
    value that changes if and only if the versioned content changes.

    ``object_type`` and ``authority_key`` are carried only when the contributing
    retrieval path recorded them. A lineage target appended while traversing an
    edge names its projection and subject but not its authority, and emitting a
    blank there would state an unknown as if it were a value. The key is omitted
    instead, which the schema allows and requires to be non-empty when present.
    """

    selection = result.get("selection")
    included = selection.get("included") if isinstance(selection, Mapping) else None
    revisions: list[dict[str, Any]] = []
    revision_ids: list[str] = []
    for item in included or ():
        if not isinstance(item, Mapping):
            continue
        revision_id = str(item.get("claim_id") or "").strip()
        if not revision_id:
            continue
        revision_ids.append(revision_id)
        revision = {
            "revision_id": revision_id,
            "projection_id": str(item.get("projection_id") or "").strip(),
            "subject_ref": str(item.get("subject_ref") or "").strip(),
            "href": _knowledge_claim_href(revision_id),
        }
        for optional_key in ("object_type", "authority_key"):
            value = str(item.get(optional_key) or "").strip()
            if value:
                revision[optional_key] = value
        revisions.append(revision)
    return {
        "corpus_version": _sha256(sorted(revision_ids)),
        "href": _KNOWLEDGE_WORKSPACE_PATH,
        "revisions": revisions,
    }


def _version_identity(
    context: KnowledgeRequestContext,
    *,
    using: str,
    profile_ref: str,
    profile_revision: Any,
    result: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "brain": _brain_version_identity(
            context,
            using=using,
            profile_ref=profile_ref,
            profile_revision=profile_revision,
        ),
        "knowledge": _knowledge_version_identity(result),
    }


def operational_context(
    context: KnowledgeRequestContext,
    *,
    question: str,
    question_class: str,
    anchors: Sequence[Mapping[str, Any]],
    freshness_policy: Mapping[str, Any],
    budgets: Mapping[str, Any],
    context_profile_ref: str,
    context_profile_revision: str,
    evidence_policy: Mapping[str, Any],
    time_horizon: Mapping[str, Any],
    selection_lens: Mapping[str, Any] | None = None,
    consumer_surface: str = "",
    intent: str = "",
    as_of: datetime | None = None,
    query: str = "",
    account_competitor: str | None = None,
) -> dict[str, Any]:
    """Build accepted-only context and describe, but never execute, live reads."""

    _validate_context(context, write=False)
    query = str(query or "").strip().lower()
    if len(query) > 512:
        raise KnowledgeServiceError("query exceeds the 512-character limit")
    question = _normalize(question, "question", max_length=512)
    question_class = _normalize(question_class, "question_class", max_length=120)
    context_profile_ref = _normalize(context_profile_ref, "context_profile_ref", max_length=255)
    context_profile_revision = _normalize(
        context_profile_revision, "context_profile_revision", max_length=80
    )
    if (
        not isinstance(anchors, Sequence)
        or isinstance(anchors, (str, bytes))
        or len(anchors) > 20
        or (not anchors and not query)
    ):
        raise KnowledgeServiceError("provide a topic query or between 1 and 20 anchors")
    normalized_anchors: list[dict[str, Any]] = []
    for anchor in anchors:
        if not isinstance(anchor, Mapping):
            raise KnowledgeServiceError("each anchor must be an object")
        object_type = _normalize(
            anchor.get("object_type"), "anchor.object_type", max_length=120
        ).lower()
        canonical_id = _normalize(anchor.get("canonical_id"), "anchor.canonical_id", max_length=512)
        external_ids = anchor.get("external_ids", [])
        if not isinstance(external_ids, list) or len(external_ids) > 20:
            raise KnowledgeServiceError("anchor.external_ids must contain at most 20 identifiers")
        external_refs = []
        for item in external_ids:
            if isinstance(item, str):
                # Existing internal callers persist canonical anchor references.
                external_refs.append(item)
            elif isinstance(item, Mapping) and set(item) == {"authority", "external_id"}:
                authority = _normalize(item["authority"], "anchor.authority", max_length=120)
                external_id = _normalize(item["external_id"], "anchor.external_id", max_length=512)
                external_refs.append(f"{authority}:{external_id}")
            else:
                raise KnowledgeServiceError("anchor.external_ids contains an invalid identifier")
        try:
            normalized_external_ids = normalize_anchor_refs(external_refs)
        except ValidationError as exc:
            raise KnowledgeServiceError(
                "anchor.external_ids contains an invalid reference"
            ) from exc
        normalized_anchors.append(
            {
                "object_type": object_type,
                "canonical_id": canonical_id,
                "external_ids": normalized_external_ids,
            }
        )
    for label, value in (
        ("freshness_policy", freshness_policy),
        ("budgets", budgets),
        ("evidence_policy", evidence_policy),
        ("time_horizon", time_horizon),
    ):
        if not isinstance(value, Mapping):
            raise KnowledgeServiceError(f"{label} must be an object")
    requested_as_of = as_of
    as_of = _parse_observed_at(requested_as_of or timezone.now())
    max_depth = int(_positive_budget(budgets, "max_depth", 2, MAX_EXPANSION_DEPTH))
    max_objects = int(_positive_budget(budgets, "max_objects", 50, MAX_EXPANSION_OBJECTS))
    max_live_reads = int(_nonnegative_budget(budgets, "max_live_reads", 4, MAX_LIVE_READS))
    max_tokens = int(_positive_budget(budgets, "max_context_tokens", 4_000, MAX_CONTEXT_TOKENS))
    max_latency_ms = int(_positive_budget(budgets, "max_latency_ms", 2_000, MAX_LATENCY_MS))
    max_cost_usd = float(_nonnegative_budget(budgets, "max_cost_usd", 0.1, MAX_COST_USD))
    stale_after = freshness_policy.get("max_age_seconds", 86_400)
    if isinstance(stale_after, bool) or not isinstance(stale_after, int) or stale_after < 0:
        raise KnowledgeServiceError("max_age_seconds must be a positive integer")
    stale_behavior = str(freshness_policy.get("on_stale", "require_live_readback")).strip()
    if stale_behavior not in {"deny", "return_partial", "require_live_readback"}:
        raise KnowledgeServiceError("unsupported stale_behavior")
    # Slice 1B: the article kill switch is read once, before the epistemic
    # classes resolve, because the server default grows `authored` while
    # the flag is on (PRD item 2). A caller that lists classes without
    # `authored` still gets no articles; a caller may now list it.
    articles_flag = articles_in_context_enabled(context)
    default_epistemic_classes = (
        ("observed", "asserted", "derived", "authored")
        if articles_flag
        else ("observed", "asserted", "derived")
    )
    allowed_epistemic = set(
        evidence_policy.get("allowed_epistemic_classes", default_epistemic_classes)
    )
    if not allowed_epistemic or not allowed_epistemic <= _EPISTEMIC_CLASSES:
        raise KnowledgeServiceError("evidence policy has invalid epistemic classes")
    normalized_lens = _normalize_selection_lens(selection_lens)
    request_envelope = {
        "question": question,
        "question_class": question_class,
        "anchors": normalized_anchors,
        "query": query,
        "freshness_policy": dict(freshness_policy),
        "budgets": dict(budgets),
        "context_profile_ref": context_profile_ref,
        "context_profile_revision": context_profile_revision,
        "evidence_policy": dict(evidence_policy),
        "time_horizon": dict(time_horizon),
        "selection_lens": normalized_lens,
        "consumer_surface": consumer_surface,
        "intent": intent,
        "as_of": (
            _parse_observed_at(requested_as_of).isoformat() if requested_as_of is not None else None
        ),
    }
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        priority_page_ids: set[str] = set()
        competitor_name = " ".join((account_competitor or "").split()).casefold()
        if competitor_name and normalized_anchors:
            competitors = BrainPage.objects.using(knowledge_alias).filter(
                organization_id=context.organization_id,
                page_type=BrainPage.PageType.COMPETITOR,
                status=BrainPage.Status.ACCEPTED,
            ).values("id", "title", "facets")
            matched = []
            for page in competitors:
                facets = page["facets"] if isinstance(page["facets"], dict) else {}
                aliases = facets.get("aliases")
                names = [page["title"]] + (aliases if isinstance(aliases, list) else [])
                if any(
                    isinstance(name, str)
                    and " ".join(name.split()).casefold() == competitor_name
                    for name in names
                ):
                    matched.append(page["id"])
            if len(matched) == 1:
                priority_page_ids.add(str(matched[0]))
                links = BrainLink.objects.using(knowledge_alias).filter(
                    organization_id=context.organization_id,
                    target_page_id=matched[0],
                    source_page__organization_id=context.organization_id,
                    source_page__page_type=BrainPage.PageType.BATTLE_CARD,
                    source_page__status=BrainPage.Status.ACCEPTED,
                ).filter(Q(status__isnull=True) | Q(status="accepted"))
                priority_page_ids.update(
                    str(page_id) for page_id in links.values_list("source_page_id", flat=True)
                )
                request_envelope["account_competitor_page_ids"] = sorted(priority_page_ids)
        request_hash = _request_hash("operational_context", request_envelope)
        replay = _existing_replay(
            context,
            operation="operational_context",
            request_hash=request_hash,
            bind_access_grants=True,
        )
        if replay is not None:
            replay_result, replay_row = replay
            # A result recorded before the version identity existed replays with
            # the versions resolved now. `setdefault` leaves an attested payload
            # untouched, so a caller repeating a request still sees the identity
            # the receipt was written with, while an older one is not handed back
            # without the identity this contract exists to provide.
            #
            # The two cases are not equally attested. A payload that already
            # carries the block was hashed with it, so `result_hash` covers the
            # identity. One that did not is reconstructed here from the stored
            # `selection`, which is the only read available without rewriting an
            # append-only receipt -- so for that case `result_hash` still attests
            # the stored payload alone, and nothing on the returned receipt marks
            # the block as reconstructed; a reader who must know would have to
            # re-hash the payload without it. The brain half reports
            # `current_revision`/`is_current` because it necessarily reflects the
            # Brain as it stands now. The knowledge half is derived from the
            # stored selection, so it names the exact revisions that request used
            # either way.
            replay_result.setdefault(
                "version_identity",
                _version_identity(
                    context,
                    using=knowledge_alias,
                    profile_ref=context_profile_ref,
                    profile_revision=context_profile_revision,
                    result=replay_result,
                ),
            )
            replay_result["receipt"] = _operational_receipt(replay_row, replay_result)
            return replay_result
        anchor_ids = [row["canonical_id"] for row in normalized_anchors]
        anchor_id_set = set(anchor_ids)
        anchor_ref_set = {
            f"{row['object_type']}:{row['canonical_id']}".lower() for row in normalized_anchors
        } | {external_id for row in normalized_anchors for external_id in row["external_ids"]}
        # Dimensions are immutable on the accepted revision, not on the
        # mutable identity projection. Include candidates through their
        # accepted revision payload so a projection update cannot widen a lens.
        # Resolve direct projection matches and revision-level matches without a
        # cross-table LEFT OUTER JOIN + wide SELECT DISTINCT over all columns of
        # AcceptedKnowledgeProjection.
        direct_projection_scope = Q(pk__in=[])
        for anchor in normalized_anchors:
            direct_projection_scope |= Q(
                object_type=anchor["object_type"], subject_ref=anchor["canonical_id"]
            )
        revision_scope = Q(pk__in=[])
        has_revision_scope = False
        organization_anchor_ids: list[str] = []
        if normalized_lens["dimensions"]["inherit_unscoped"]:
            # `_context_dimensions_selection` admits an unscoped claim whose
            # subject names an anchored entity ("anchored_unscoped") even when
            # the claim's object_type differs from the anchor's --
            # organization-wide claims publish under their claim object type
            # (for example "organization_guidance"), not "organization" -- so
            # the scan must reach those claims by subject alone. Only the
            # organization anchor is matched bare: an entity anchor's bare
            # identifier can collide across object types -- an unscoped
            # "account:shared-id" claim is not about "order:shared-id" just
            # because both read "shared-id" -- so entity anchors keep the
            # exact (object_type, subject_ref) join above.
            organization_anchor_ids = sorted(
                {
                    anchor["canonical_id"]
                    for anchor in normalized_anchors
                    if anchor["object_type"] == "organization"
                }
            )
        for anchor_ref in sorted(anchor_ref_set):
            revision_scope |= Q(anchor_refs__contains=[anchor_ref])
            has_revision_scope = True
        for key, values in normalized_lens["dimensions"]["include"].items():
            for value in values:
                revision_scope |= Q(context_dimensions__contains={key: [value]})
                has_revision_scope = True
        projection_scan_limit = min(max_objects * 10, 1_000)
        relationship_evidence_projection_ids = _evidence_only_projection_ids(
            _visible_relationship_queryset(context, now=as_of)
        )
        authorized_projection_candidates = (
            _authorized_projections(context)
            .filter(
                organization_id=context.organization_id,
                status=AcceptedKnowledgeProjection.Status.ACTIVE,
            )
            .defer("search_document")
            .exclude(id__in=relationship_evidence_projection_ids)
        )
        if query and not normalized_anchors:
            # Anchorless free-text reads rank by recall BEFORE the scan cap so
            # a relevance-blind cut can no longer drop the better rows first.
            projections = list(
                _ranked_recall_queryset(
                    authorized_projection_candidates,
                    query,
                    deterministic_order=(
                        "object_type",
                        "subject_ref",
                        "publisher_key",
                        "id",
                    ),
                )[: projection_scan_limit + 1]
            )
        else:
            from .brain_publication import PUBLISHER_KEY as _BRAIN_PUB_KEY

            with _bound_tenant_read(context.organization_id):
                if organization_anchor_ids:
                    org_subject_proj_ids = list(
                        AcceptedKnowledgeProjection.all_objects.filter(
                            organization_id=context.organization_id,
                            status=AcceptedKnowledgeProjection.Status.ACTIVE,
                            subject_ref__in=organization_anchor_ids,
                        )
                        .values_list("id", flat=True)
                        .order_by()
                    )
                    if org_subject_proj_ids:
                        revision_scope |= Q(
                            projection_id__in=org_subject_proj_ids,
                            context_dimensions={},
                        )
                        has_revision_scope = True
                matched_projection_ids: set[uuid.UUID] = set()
                if normalized_anchors:
                    matched_projection_ids.update(
                        AcceptedKnowledgeProjection.all_objects.filter(
                            organization_id=context.organization_id,
                            status=AcceptedKnowledgeProjection.Status.ACTIVE,
                        )
                        .filter(direct_projection_scope)
                        .values_list("id", flat=True)
                        .order_by()
                    )
                if has_revision_scope:
                    matched_projection_ids.update(
                        AcceptedKnowledgeRevision.all_objects.filter(
                            organization_id=context.organization_id,
                        )
                        .filter(revision_scope)
                        .values_list("projection_id", flat=True)
                        .order_by()
                    )
            if not matched_projection_ids:
                projections = []
            else:
                scoped_candidates = authorized_projection_candidates.filter(
                    id__in=matched_projection_ids
                )
                if query:
                    # Explicit anchors behave exactly as today: anchors are fixed and
                    # the query only narrows them (contract rule).
                    scoped_candidates = scoped_candidates.filter(
                        search_document__icontains=query
                    )
                projections = list(
                    scoped_candidates.annotate(
                        _is_non_brain_pub=Case(
                            When(publisher_key=_BRAIN_PUB_KEY, then=Value(0)),
                            default=Value(1),
                            output_field=IntegerField(),
                        )
                    ).order_by(
                        "_is_non_brain_pub",
                        "object_type",
                        "subject_ref",
                        "publisher_key",
                        "id",
                    )[: projection_scan_limit + 1]
                )
        projection_scan_truncated = len(projections) > projection_scan_limit
        if projection_scan_truncated:
            projections = projections[:projection_scan_limit]
        claims: list[dict[str, Any]] = []
        relationships: list[dict[str, Any]] = []
        relationship_evidence_by_id: dict[str, dict[str, Any]] = {}
        contradictions: list[dict[str, Any]] = []
        unknowns: list[dict[str, Any]] = []
        live_reads: list[dict[str, Any]] = []
        matched_subjects: set[str] = set()
        matched_anchor_refs: set[str] = set()
        matched_projections: list[AcceptedKnowledgeProjection] = []
        token_count = 0
        truncated = projection_scan_truncated
        denied = False
        selection_excluded: list[dict[str, Any]] = []
        eligible_records: list[dict[str, Any]] = []
        # Literal-pass revision maps, rebound by the closure on each candidate
        # pass and read by the change-question branch below; without the outer
        # bindings those names resolve as globals from that branch.
        current_revision_by_id: dict[uuid.UUID, AcceptedKnowledgeRevision] = {}
        current_evidence_by_revision: dict[uuid.UUID, list[dict[str, Any]]] = {}

        def collect_candidates(
            candidates: Sequence[AcceptedKnowledgeProjection], *, entity_anchor: str = ""
        ) -> None:
            nonlocal truncated, denied, current_revision_by_id, current_evidence_by_revision
            selection_anchor_ids = (
                {entity_anchor.split(":", 1)[1]} if entity_anchor else anchor_id_set
            )
            selection_anchor_refs = {entity_anchor} if entity_anchor else anchor_ref_set
            current_revisions = list(
                AcceptedKnowledgeRevision.all_objects.filter(
                    organization_id=context.organization_id,
                    id__in=[
                        projection.current_revision_id
                        for projection in candidates
                        if projection.current_revision_id
                    ],
                ).select_related("candidate", "access_policy")
            )
            current_revision_by_id = {revision.id: revision for revision in current_revisions}
            current_evidence_by_revision = _evidence_rows_by_revision(current_revisions)
            # Claims read the revision applicable at as_of; the change-question
            # branch below keeps the current-pointer maps so an explicit
            # planning read still narrates pending future-effective revisions.
            applicable_revision_by_projection, applicable_evidence_by_revision = (
                _applicable_revision_maps(
                    candidates,
                    organization_id=context.organization_id,
                    as_of=as_of,
                    current_revision_by_id=current_revision_by_id,
                    current_evidence_by_revision=current_evidence_by_revision,
                )
            )
            for projection in candidates:
                if int((time.monotonic() - started) * 1000) >= max_latency_ms:
                    truncated = True
                    break
                revision = applicable_revision_by_projection.get(projection.id)
                if revision is None:
                    pointer = current_revision_by_id.get(projection.current_revision_id)
                    selection_excluded.append(
                        {
                            "projection_id": str(projection.id),
                            "subject_ref": projection.subject_ref,
                            "reason": (
                                "missing_accepted_revision"
                                if pointer is None or pointer.projection_id != projection.id
                                else "not_yet_effective"
                            ),
                        }
                    )
                    continue
                # The applicable revision can be a superseded predecessor whose
                # own access policy is stricter than the projection's current
                # pointer (a future revision resets ``required_access_grants``
                # on publication). ``_authorized_projections`` only saw the
                # projection-level grant, so a non-current selection must pass
                # the revision-level gate the historical branch already applies.
                if (
                    projection.current_revision_id != revision.id
                    and not _accepted_revision_is_authorized(
                        context, revision, projection=projection
                    )
                ):
                    selection_excluded.append(
                        {
                            "projection_id": str(projection.id),
                            "subject_ref": projection.subject_ref,
                            "claim_id": str(revision.id),
                            "reason": "historical_access_denied",
                        }
                    )
                    continue
                if entity_anchor and entity_anchor not in normalize_anchor_refs(
                    revision.anchor_refs
                ):
                    selection_excluded.append(
                        {
                            "projection_id": str(projection.id),
                            "subject_ref": projection.subject_ref,
                            "claim_id": str(revision.id),
                            "reason": "entity_anchor_mismatch",
                        }
                    )
                    continue
                dimension_allowed, dimension_reason, matched_dimensions = _dimension_selection(
                    revision,
                    subject_ref=projection.subject_ref,
                    anchor_ids=selection_anchor_ids,
                    anchor_refs=selection_anchor_refs,
                    lens=normalized_lens,
                )
                if query and not normalized_anchors and not entity_anchor:
                    dimension_allowed, dimension_reason, matched_dimensions = (
                        _context_dimensions_selection(
                            revision.context_dimensions,
                            subject_ref=projection.subject_ref,
                            anchor_ids={projection.subject_ref},
                            lens=normalized_lens,
                        )
                    )
                if not dimension_allowed:
                    selection_excluded.append(
                        {
                            "projection_id": str(projection.id),
                            "subject_ref": projection.subject_ref,
                            "claim_id": str(revision.id),
                            "reason": dimension_reason,
                        }
                    )
                    continue
                if revision.epistemic_class not in allowed_epistemic:
                    unknowns.append(
                        f"{projection.subject_ref}: {revision.epistemic_class} claim excluded by policy"
                    )
                    selection_excluded.append(
                        {
                            "projection_id": str(projection.id),
                            "subject_ref": projection.subject_ref,
                            "claim_id": str(revision.id),
                            "reason": "epistemic_class_excluded",
                        }
                    )
                    continue
                citations = applicable_evidence_by_revision.get(revision.id, [])
                source_selectors = _source_selectors(projection, revision, citations)
                source_allowed, source_reason, source_weight, matched_sources = _source_selection(
                    source_selectors, normalized_lens
                )
                if not source_allowed:
                    selection_excluded.append(
                        {
                            "projection_id": str(projection.id),
                            "subject_ref": projection.subject_ref,
                            "claim_id": str(revision.id),
                            "reason": source_reason,
                        }
                    )
                    continue
                age_seconds = max(0, int((as_of - revision.as_of).total_seconds()))
                stale = (
                    revision.valid_until is not None and revision.valid_until < as_of
                ) or age_seconds > stale_after
                if stale:
                    if stale_behavior == "deny":
                        denied = True
                        unknowns.append(f"{projection.subject_ref}: accepted claim is stale")
                        selection_excluded.append(
                            {
                                "projection_id": str(projection.id),
                                "subject_ref": projection.subject_ref,
                                "claim_id": str(revision.id),
                                "reason": "stale_denied",
                            }
                        )
                        continue
                    if len(live_reads) < max_live_reads:
                        live_reads.append(
                            {
                                "authority": projection.publisher_key,
                                "capability_key": f"read_{projection.object_type}",
                                "object_type": projection.object_type,
                                "canonical_id": projection.subject_ref,
                                "reason": "stale_copy",
                            }
                        )
                    if stale_behavior == "require_live_readback":
                        unknowns.append(
                            f"{projection.subject_ref}: accepted claim requires a live readback"
                        )
                        selection_excluded.append(
                            {
                                "projection_id": str(projection.id),
                                "subject_ref": projection.subject_ref,
                                "claim_id": str(revision.id),
                                "reason": "live_readback_required",
                            }
                        )
                        continue
                eligible_records.append(
                    {
                        "projection": projection,
                        "revision": revision,
                        "citations": citations,
                        "stale": stale,
                        "weight": source_weight,
                        "source_selectors": source_selectors,
                        "matched_sources": matched_sources,
                        "matched_dimensions": matched_dimensions,
                        "dimension_reason": dimension_reason,
                    }
                )

        literal_projection_ids = {projection.id for projection in projections}
        collect_candidates(projections)
        entity_context_expanded = False
        seed_contradictions = None
        seed_record_count = len(eligible_records)
        # Entity-topic seeds stay whole-phrase only: exactly today's seed set.
        # Multi-term matches keep entering the ranked scan and the candidate
        # list, ranked below phrase hits, but a row that matched only a shared
        # generic word must not grow the anchor set past one entity and
        # silently switch the expansion off. The fallback path (no usable
        # term) matches the whole phrase by definition, so its rows default to
        # phrase-seeded.
        phrase_seed_projection_ids = {
            projection.id
            for projection in projections
            if getattr(projection, "_recall_phrase_hit", 1) == 1
        }
        phrase_seed_records = [
            record
            for record in eligible_records
            if record["projection"].id in phrase_seed_projection_ids
        ]
        if (
            question_class == "current_state"
            and query
            and not normalized_anchors
            and phrase_seed_records
            and not truncated
            and not denied
            and not selection_excluded
        ):
            seed_anchors = [
                {
                    ref
                    for ref in normalize_anchor_refs(record["revision"].anchor_refs)
                    if not ref.startswith("organization:")
                }
                for record in phrase_seed_records
            ]
            shared_anchors = set().union(*seed_anchors)
            if len(shared_anchors) == 1 and all(len(refs) == 1 for refs in seed_anchors):
                seed_contradictions = _authorized_current_contradiction_refs(
                    context,
                    [record["revision"].id for record in phrase_seed_records],
                    as_of=as_of,
                )
                if not any(seed_contradictions.values()):
                    # One shared scan and deadline; this is not a second request.
                    remaining_scan = projection_scan_limit - len(projections)
                    if (
                        remaining_scan <= 0
                        or int((time.monotonic() - started) * 1000) >= max_latency_ms
                    ):
                        truncated = True
                    else:
                        entity_anchor = next(iter(shared_anchors))
                        with _bound_tenant_read(context.organization_id):
                            sibling_projection_ids = set(
                                AcceptedKnowledgeRevision.all_objects.filter(
                                    organization_id=context.organization_id,
                                    anchor_refs__contains=[entity_anchor],
                                )
                                .values_list("projection_id", flat=True)
                                .order_by()
                            )
                        siblings = (
                            list(
                                authorized_projection_candidates.exclude(id__in=literal_projection_ids)
                                .filter(id__in=sibling_projection_ids)
                                .order_by("object_type", "subject_ref", "publisher_key", "id")[
                                    : remaining_scan + 1
                                ]
                            )
                            if sibling_projection_ids
                            else []
                        )
                        if len(siblings) > remaining_scan:
                            siblings = siblings[:remaining_scan]
                            truncated = True
                        projections.extend(siblings)
                        entity_context_expanded = bool(siblings)
                        collect_candidates(siblings, entity_anchor=entity_anchor)

        authorized_root_refs = (
            seed_contradictions
            if seed_contradictions is not None and len(eligible_records) == seed_record_count
            else _authorized_current_contradiction_refs(
                context,
                [record["revision"].id for record in eligible_records],
                as_of=as_of,
            )
        )
        for record in eligible_records:
            record["authorized_contradiction_refs"] = authorized_root_refs.get(
                str(record["revision"].id), []
            )

        conflict_policy = normalized_lens["conflicts"]
        selected_records: list[dict[str, Any]] = []
        handled_conflict_revision_ids: set[str] = set()
        for subject_ref, claim_type, records in _operational_conflict_groups(eligible_records):
            resolution = _resolve_conflict_group(
                records,
                conflict_policy=conflict_policy,
                subject_ref=subject_ref,
                claim_type=claim_type,
            )
            selected_records.extend(resolution["selected"])
            selection_excluded.extend(resolution["excluded"])
            contradictions.extend(resolution["contradictions"])
            unknowns.extend(resolution["unknowns"])
            denied = denied or resolution["denied"]
            handled_conflict_revision_ids.update(resolution["handled_ids"])

        # Recall-aware claim order for anchorless topic reads (G1b, decision
        # B 2026-09-29): claims keep their ranked scan position — whole-phrase
        # hits first, then matched-term count, then the deterministic key —
        # so the token cut keeps the most relevant rows. Expansion siblings
        # follow the literal scan. Anchored reads are NOT ranked: they keep
        # the legacy order (weight first among literal rows) byte-for-byte,
        # so a profile with non-uniform source_weights cannot be silently
        # reordered by this slice.
        if query and not normalized_anchors:
            scan_position = {
                projection.id: position for position, projection in enumerate(projections)
            }
            selected_records.sort(
                key=lambda record: (
                    record["projection"].id not in literal_projection_ids,
                    scan_position.get(record["projection"].id, len(projections)),
                    -record["weight"],
                    record["projection"].object_type,
                    record["projection"].subject_ref,
                    record["projection"].publisher_key,
                    str(record["projection"].id),
                )
            )
        else:
            from .brain_publication import (
                PUBLISHER_KEY as _BRAIN_PUB_KEY,
                SERVING_PAGE_TYPES as _SERVING_TYPES,
            )

            _type_rank = {
                pt: idx
                for idx, pt in enumerate((*_SERVING_TYPES, "customer-proof"))
            }
            selected_records.sort(
                key=lambda record: (
                    record["projection"].object_type,
                    record["projection"].subject_ref,
                    record["projection"].publisher_key,
                    str(record["projection"].id),
                )
            )
            _distinct_brain_types = {
                str(record["revision"].payload.get("page_type") or "")
                for record in selected_records
                if record["projection"].publisher_key == _BRAIN_PUB_KEY
            }
            _round_robin_brain_types = (
                len(selected_records) > max_objects
                and len(_distinct_brain_types) >= len(_SERVING_TYPES)
            )
            _type_seen: dict[str, int] = {}
            _brain_order: dict[uuid.UUID, tuple[int, int, int]] = {}
            for record in selected_records:
                proj = record["projection"]
                if proj.publisher_key == _BRAIN_PUB_KEY:
                    if _round_robin_brain_types:
                        pt = str(record["revision"].payload.get("page_type") or "")
                        occ = _type_seen.get(pt, 0)
                        _type_seen[pt] = occ + 1
                        _brain_order[proj.id] = (0, occ, _type_rank.get(pt, len(_SERVING_TYPES)))
                    else:
                        _brain_order[proj.id] = (0, 0, 0)
                else:
                    _brain_order[proj.id] = (1, 0, 0)
            selected_records.sort(
                key=lambda record: (
                    bool(priority_page_ids)
                    and str(record["revision"].payload.get("page_id") or "") not in priority_page_ids,
                    record["projection"].id not in literal_projection_ids,
                    -record["weight"],
                    _brain_order.get(record["projection"].id, (1, 0, 0)),
                    record["projection"].object_type,
                    record["projection"].subject_ref,
                    record["projection"].publisher_key,
                    str(record["projection"].id),
                )
            )
        # Slice 1 judge step: reorder the first judged window before the
        # token cut, so the budget keeps the rows the judge finds most
        # relevant. Anchored reads are exactly as today (no judge block);
        # any judge failure leaves the deterministic order untouched.
        # Slice 1B: articles apply only on an anchorless query read that
        # inherits unscoped rows and allows `authored`; the article rerank
        # then shares this read's one monotonic deadline with the claim
        # rerank (PRD Slice 1B item 5).
        judge_order: tuple[int, ...] | None = None
        judge_block: dict[str, Any] | None = None
        judge_deadline: float | None = None
        claim_judge_window = bool(query) and not normalized_anchors and bool(selected_records)
        articles_eligible = (
            articles_flag
            and bool(query)
            and not normalized_anchors
            and "authored" in allowed_epistemic
            and bool(normalized_lens["dimensions"]["inherit_unscoped"])
        )
        if claim_judge_window or articles_eligible:
            judge_flag = rerank_enabled(context)
            if judge_flag:
                judge_deadline = time.monotonic() + RERANK_DEADLINE_SECONDS
        else:
            judge_flag = False
        if claim_judge_window:
            judge_candidates = [
                RerankCandidate(
                    ref=str(record["projection"].id),
                    object_type=record["projection"].object_type,
                    subject_ref=record["projection"].subject_ref,
                    text=str(
                        _accepted_claim_text(
                            record["revision"].payload,
                            claim_type=record["revision"].claim_type,
                        )
                    ),
                )
                for record in selected_records[:RERANK_MAX_CANDIDATES]
            ]
            judge_order, judge_block = _judge_order_for(
                context,
                query=query,
                candidates=judge_candidates,
                enabled=judge_flag,
                deadline=judge_deadline,
            )
            if judge_order is not None:
                judged_window = selected_records[:RERANK_MAX_CANDIDATES]
                records_rest = selected_records[RERANK_MAX_CANDIDATES:]
                selected_records = [judged_window[index] for index in judge_order] + records_rest

        selection_included: list[dict[str, Any]] = []
        for record in selected_records:
            projection = record["projection"]
            revision = record["revision"]
            citations = record["citations"]
            if (
                entity_context_expanded
                and projection.id not in literal_projection_ids
                and int((time.monotonic() - started) * 1000) >= max_latency_ms
            ):
                truncated = True
                break
            if len(claims) >= max_objects:
                truncated = True
                break
            claim = {
                "claim_id": str(revision.id),
                "text": _accepted_claim_text(revision.payload, claim_type=revision.claim_type),
                "authority": f"accepted:{revision.authority_key}@{revision.authority_version}",
                "freshness": "stale" if record["stale"] else "fresh",
                "evidence_ids": [row["evidence_id"] for row in citations],
                "epistemic_class": revision.epistemic_class,
                "valid_from": revision.effective_at.isoformat(),
                "context_dimensions": normalize_context_dimensions(revision.context_dimensions),
                "anchor_refs": normalize_anchor_refs(revision.anchor_refs),
                "selection_weight": record["weight"],
                **(
                    {"valid_until": revision.valid_until.isoformat()}
                    if revision.valid_until
                    else {}
                ),
            }
            claim_unknowns = (
                [f"{revision.id}: {value}" for value in revision.payload.get("unknowns", [])]
                if revision.claim_type == "reflection_finding"
                else []
            )
            proposed_tokens = math.ceil(
                len(_canonical_json([claim, claim_unknowns]).encode("utf-8")) / 4
            )
            if token_count + proposed_tokens > max_tokens:
                truncated = True
                break
            token_count += proposed_tokens
            claims.append(claim)
            unknowns.extend(claim_unknowns)
            matched_subjects.add(projection.subject_ref)
            matched_anchor_refs.update(claim["anchor_refs"])
            matched_projections.append(projection)
            selection_included.append(
                {
                    "projection_id": str(projection.id),
                    "claim_id": str(revision.id),
                    "object_type": projection.object_type,
                    "subject_ref": projection.subject_ref,
                    "authority_key": revision.authority_key,
                    "anchor_refs": normalize_anchor_refs(revision.anchor_refs),
                    "reason": record["dimension_reason"],
                    "matched_dimensions": record["matched_dimensions"],
                    "matched_source_selectors": record["matched_sources"],
                    "weight": record["weight"],
                }
            )
            citation_ids = [row["evidence_id"] for row in citations]
            authorized_contradiction_refs = _record_contradiction_refs(record)
            if (
                str(revision.id) not in handled_conflict_revision_ids
                and authorized_contradiction_refs
                and len(citation_ids) >= 2
            ):
                contradictions.append(
                    {
                        "field": revision.claim_type,
                        "authorities": [
                            f"accepted:{revision.authority_key}",
                            *authorized_contradiction_refs,
                        ][:2],
                        "evidence_ids": citation_ids[:2],
                        "disposition": conflict_policy["on_unresolved"],
                    }
                )
            elif (
                str(revision.id) not in handled_conflict_revision_ids
                and authorized_contradiction_refs
            ):
                unknowns.append(f"{projection.subject_ref}: conflict lacks two citable sources")
        if question_class in {"lineage", "policy_explanation"} and not truncated:
            queue: deque[tuple[uuid.UUID, int]] = deque(
                (projection.id, 0) for projection in matched_projections
            )
            seen_relationships: set[uuid.UUID] = set()
            seen_projections: set[uuid.UUID] = {projection.id for projection in matched_projections}
            while queue and len(relationships) < max_objects:
                depth = queue[0][1]
                frontier: list[uuid.UUID] = []
                while queue and queue[0][1] == depth:
                    source_id, _ = queue.popleft()
                    if depth < max_depth:
                        frontier.append(source_id)
                if not frontier:
                    continue
                source_rank = {projection_id: rank for rank, projection_id in enumerate(frontier)}
                remaining_relationship_slots = max_objects - len(relationships)
                frontier_scan_limit = min(remaining_relationship_slots * 10, 1_000)
                source_order = Case(
                    *[
                        When(source_projection_id=projection_id, then=Value(rank))
                        for projection_id, rank in source_rank.items()
                    ],
                    default=Value(len(source_rank)),
                    output_field=IntegerField(),
                )
                edges = list(
                    _visible_relationship_queryset(context, now=as_of)
                    .filter(source_projection_id__in=frontier)
                    .select_related(
                        "source_projection",
                        "target_projection",
                        "evidence_revision",
                    )
                    .defer(
                        "source_projection__search_document",
                        "target_projection__search_document",
                    )
                    .annotate(_source_rank=source_order)
                    .order_by(
                        "_source_rank",
                        "relationship_type",
                        "target_projection_id",
                        "id",
                    )[: frontier_scan_limit + 1]
                )
                if len(edges) > frontier_scan_limit:
                    edges = edges[:frontier_scan_limit]
                    truncated = True
                edge_revision_ids = {
                    revision_id
                    for edge in edges
                    for revision_id in (
                        edge.source_projection.current_revision_id,
                        edge.target_projection.current_revision_id,
                        edge.evidence_revision_id,
                    )
                    if revision_id
                }
                edge_revisions = list(
                    AcceptedKnowledgeRevision.all_objects.filter(
                        organization_id=context.organization_id,
                        id__in=edge_revision_ids,
                    ).select_related("candidate", "access_policy")
                )
                edge_revision_by_id = {revision.id: revision for revision in edge_revisions}
                edge_evidence_by_revision = _evidence_rows_by_revision(edge_revisions)
                edge_applicable_by_projection, edge_applicable_evidence = _applicable_revision_maps(
                    [edge.source_projection for edge in edges]
                    + [edge.target_projection for edge in edges],
                    organization_id=context.organization_id,
                    as_of=as_of,
                    current_revision_by_id=edge_revision_by_id,
                    current_evidence_by_revision=edge_evidence_by_revision,
                )
                lineage_candidates: list[dict[str, Any]] = []
                for edge in edges:
                    if edge.id in seen_relationships:
                        continue
                    source_revision = edge_applicable_by_projection.get(edge.source_projection_id)
                    target_revision = edge_applicable_by_projection.get(edge.target_projection_id)
                    if target_revision is None:
                        target_pointer = edge_revision_by_id.get(
                            edge.target_projection.current_revision_id
                        )
                        selection_excluded.append(
                            {
                                "projection_id": str(edge.target_projection_id),
                                "subject_ref": edge.target_projection.subject_ref,
                                "reason": (
                                    "missing_accepted_revision"
                                    if target_pointer is None
                                    or target_pointer.projection_id != edge.target_projection_id
                                    else "not_yet_effective"
                                ),
                            }
                        )
                        continue
                    # A future target revision drops the projection's ACL, but
                    # the applicable predecessor keeps its own policy: enforce
                    # the revision-level gate before the edge is emitted, exactly
                    # as the change/historical branch does.
                    if (
                        edge.target_projection.current_revision_id != target_revision.id
                        and not _accepted_revision_is_authorized(
                            context, target_revision, projection=edge.target_projection
                        )
                    ):
                        selection_excluded.append(
                            {
                                "projection_id": str(edge.target_projection_id),
                                "subject_ref": edge.target_projection.subject_ref,
                                "claim_id": str(target_revision.id),
                                "reason": "historical_access_denied",
                            }
                        )
                        continue
                    if (
                        source_revision is not None
                        and edge.source_projection.current_revision_id != source_revision.id
                        and not _accepted_revision_is_authorized(
                            context, source_revision, projection=edge.source_projection
                        )
                    ):
                        selection_excluded.append(
                            {
                                "projection_id": str(edge.source_projection_id),
                                "subject_ref": edge.source_projection.subject_ref,
                                "claim_id": str(source_revision.id),
                                "reason": "historical_access_denied",
                            }
                        )
                        continue
                    target_allowed, target_reason, target_matched_dimensions = _dimension_selection(
                        target_revision,
                        subject_ref=edge.target_projection.subject_ref,
                        anchor_ids={
                            *anchor_id_set,
                            edge.target_projection.subject_ref,
                        },
                        anchor_refs=anchor_ref_set,
                        lens=normalized_lens,
                    )
                    if not target_allowed:
                        selection_excluded.append(
                            {
                                "projection_id": str(edge.target_projection_id),
                                "subject_ref": edge.target_projection.subject_ref,
                                "claim_id": str(target_revision.id),
                                "reason": target_reason,
                            }
                        )
                        continue
                    if target_revision.epistemic_class not in allowed_epistemic:
                        selection_excluded.append(
                            {
                                "projection_id": str(edge.target_projection_id),
                                "subject_ref": edge.target_projection.subject_ref,
                                "claim_id": str(target_revision.id),
                                "reason": "lineage_epistemic_class_excluded",
                            }
                        )
                        continue
                    target_evidence = edge_applicable_evidence.get(target_revision.id, [])
                    (
                        target_source_allowed,
                        target_source_reason,
                        target_weight,
                        target_matched_sources,
                    ) = _source_selection(
                        _source_selectors(
                            edge.target_projection,
                            target_revision,
                            target_evidence,
                        ),
                        normalized_lens,
                    )
                    if not target_source_allowed:
                        selection_excluded.append(
                            {
                                "projection_id": str(edge.target_projection_id),
                                "subject_ref": edge.target_projection.subject_ref,
                                "claim_id": str(target_revision.id),
                                "reason": target_source_reason,
                            }
                        )
                        continue
                    target_age_seconds = max(
                        0,
                        int((as_of - target_revision.as_of).total_seconds()),
                    )
                    target_stale = (
                        target_revision.valid_until is not None
                        and target_revision.valid_until < as_of
                    ) or target_age_seconds > stale_after
                    if target_stale:
                        if stale_behavior == "deny":
                            denied = True
                            selection_excluded.append(
                                {
                                    "projection_id": str(edge.target_projection_id),
                                    "subject_ref": edge.target_projection.subject_ref,
                                    "claim_id": str(target_revision.id),
                                    "reason": "lineage_stale_denied",
                                }
                            )
                            continue
                        if len(live_reads) < max_live_reads:
                            live_reads.append(
                                {
                                    "authority": edge.target_projection.publisher_key,
                                    "capability_key": (
                                        f"read_{edge.target_projection.object_type}"
                                    ),
                                    "object_type": edge.target_projection.object_type,
                                    "canonical_id": edge.target_projection.subject_ref,
                                    "reason": "stale_copy",
                                }
                            )
                        if stale_behavior == "require_live_readback":
                            selection_excluded.append(
                                {
                                    "projection_id": str(edge.target_projection_id),
                                    "subject_ref": edge.target_projection.subject_ref,
                                    "claim_id": str(target_revision.id),
                                    "reason": "lineage_live_readback_required",
                                }
                            )
                            continue
                    evidence_revisions = (
                        (edge_revision_by_id.get(edge.evidence_revision_id),)
                        if edge.evidence_revision_id
                        else (source_revision, target_revision)
                    )
                    relationship_citations = [
                        evidence_row
                        for candidate_revision in evidence_revisions
                        if candidate_revision is not None
                        for evidence_row in edge_applicable_evidence.get(candidate_revision.id, [])
                    ]
                    evidence_ids = sorted({row["evidence_id"] for row in relationship_citations})
                    for evidence_row in relationship_citations:
                        relationship_evidence_by_id[evidence_row["evidence_id"]] = evidence_row
                    if not evidence_ids:
                        unknowns.append(
                            f"{edge.source_projection.subject_ref}: relationship "
                            f"{edge.relationship_type} lacks citable accepted evidence"
                        )
                        continue
                    lineage_candidates.append(
                        {
                            "edge": edge,
                            "projection": edge.target_projection,
                            "revision": target_revision,
                            "citations": relationship_citations,
                            "weight": target_weight,
                            "source_selectors": _source_selectors(
                                edge.target_projection,
                                target_revision,
                                target_evidence,
                            ),
                            "matched_dimensions": target_matched_dimensions,
                            "matched_sources": target_matched_sources,
                            "evidence_ids": evidence_ids,
                        }
                    )
                authorized_lineage_refs = _authorized_current_contradiction_refs(
                    context,
                    [record["revision"].id for record in lineage_candidates],
                    as_of=as_of,
                )
                for record in lineage_candidates:
                    record["authorized_contradiction_refs"] = authorized_lineage_refs.get(
                        str(record["revision"].id), []
                    )
                # Multiple relationship edges can point at the same accepted
                # target. Resolve that claim once, then retain every selected
                # edge; duplicate edges are not competing knowledge records.
                unique_lineage_records = list(
                    {str(record["revision"].id): record for record in lineage_candidates}.values()
                )
                selected_lineage_revision_ids: set[str] = set()
                for target_ref, target_claim_type, records in _operational_conflict_groups(
                    unique_lineage_records
                ):
                    resolution = _resolve_conflict_group(
                        records,
                        conflict_policy=conflict_policy,
                        subject_ref=target_ref,
                        claim_type=target_claim_type,
                    )
                    selection_excluded.extend(resolution["excluded"])
                    contradictions.extend(resolution["contradictions"])
                    unknowns.extend(resolution["unknowns"])
                    denied = denied or resolution["denied"]
                    handled_conflict_revision_ids.update(resolution["handled_ids"])
                    selected_lineage_revision_ids.update(
                        str(record["revision"].id) for record in resolution["selected"]
                    )
                for record in lineage_candidates:
                    if str(record["revision"].id) not in selected_lineage_revision_ids:
                        continue
                    edge = record["edge"]
                    target_revision = record["revision"]
                    relationships.append(
                        {
                            "from_id": str(edge.source_projection_id),
                            "from_ref": edge.source_projection.subject_ref,
                            "relationship_type": edge.relationship_type,
                            "to_id": str(edge.target_projection_id),
                            "to_ref": edge.target_projection.subject_ref,
                            "evidence_ids": record["evidence_ids"],
                        }
                    )
                    if not any(
                        item.get("claim_id") == str(target_revision.id)
                        for item in selection_included
                    ):
                        selection_included.append(
                            {
                                "projection_id": str(edge.target_projection_id),
                                "claim_id": str(target_revision.id),
                                "subject_ref": edge.target_projection.subject_ref,
                                "reason": "lineage_target_in_scope",
                                "matched_dimensions": record["matched_dimensions"],
                                "matched_source_selectors": record["matched_sources"],
                                "weight": record["weight"],
                            }
                        )
                    seen_relationships.add(edge.id)
                    if edge.target_projection_id not in seen_projections:
                        seen_projections.add(edge.target_projection_id)
                        queue.append((edge.target_projection_id, depth + 1))
                    if len(relationships) >= max_objects:
                        truncated = True
                        break
        if question_class == "change" and not truncated:
            revision_pairs: list[
                tuple[AcceptedKnowledgeProjection, list[AcceptedKnowledgeRevision]]
            ] = []
            current_by_projection: dict[uuid.UUID, AcceptedKnowledgeRevision] = {
                projection.id: current_revision_by_id[projection.current_revision_id]
                for projection in matched_projections
                if projection.current_revision_id in current_revision_by_id
                and current_revision_by_id[projection.current_revision_id].projection_id
                == projection.id
            }
            prior_revisions = list(
                AcceptedKnowledgeRevision.all_objects.filter(
                    organization_id=context.organization_id,
                    id__in=[
                        revision.supersedes_revision_id
                        for revision in current_by_projection.values()
                        if revision.supersedes_revision_id
                    ],
                ).select_related("candidate", "access_policy")
            )
            prior_revision_by_id = {revision.id: revision for revision in prior_revisions}
            for projection in matched_projections:
                current_revision = current_by_projection.get(projection.id)
                revisions = [current_revision] if current_revision is not None else []
                if (
                    current_revision is not None
                    and current_revision.supersedes_revision_id in prior_revision_by_id
                    and prior_revision_by_id[current_revision.supersedes_revision_id].projection_id
                    == projection.id
                ):
                    revisions.append(prior_revision_by_id[current_revision.supersedes_revision_id])
                revision_pairs.append((projection, revisions))
            authorized_prior_refs = _authorized_current_contradiction_refs(
                context,
                [
                    revisions[1].id
                    for projection, revisions in revision_pairs
                    if len(revisions) >= 2
                    and _accepted_revision_is_authorized(
                        context,
                        revisions[1],
                        projection=projection,
                    )
                ],
                as_of=as_of,
            )
            prior_evidence_by_revision = _evidence_rows_by_revision(prior_revisions)
            for projection, revisions in revision_pairs:
                if len(revisions) < 2:
                    selection_excluded.append(
                        {
                            "projection_id": str(projection.id),
                            "subject_ref": projection.subject_ref,
                            "reason": "historical_revision_missing",
                        }
                    )
                    unknowns.append(
                        f"{projection.subject_ref}: no prior accepted revision "
                        "exists inside the requested horizon"
                    )
                    continue
                current_revision, prior_revision = revisions
                if not _accepted_revision_is_authorized(
                    context,
                    prior_revision,
                    projection=projection,
                ):
                    selection_excluded.append(
                        {
                            "projection_id": str(projection.id),
                            "subject_ref": projection.subject_ref,
                            "reason": "historical_access_denied",
                        }
                    )
                    unknowns.append(
                        f"{projection.subject_ref}: prior revision is outside the "
                        "authorized scope"
                    )
                    continue
                prior_dimension_allowed, prior_dimension_reason, prior_dimensions = (
                    _context_dimensions_selection(
                        prior_revision.context_dimensions,
                        subject_ref=projection.subject_ref,
                        anchor_ids=anchor_id_set,
                        lens=normalized_lens,
                    )
                )
                if not prior_dimension_allowed:
                    selection_excluded.append(
                        {
                            "projection_id": str(projection.id),
                            "subject_ref": projection.subject_ref,
                            "claim_id": str(prior_revision.id),
                            "reason": f"historical_{prior_dimension_reason}",
                        }
                    )
                    unknowns.append(
                        f"{projection.subject_ref}: no prior accepted revision exists "
                        "inside the selected profile scope"
                    )
                    continue
                if prior_revision.epistemic_class not in allowed_epistemic:
                    selection_excluded.append(
                        {
                            "projection_id": str(projection.id),
                            "subject_ref": projection.subject_ref,
                            "claim_id": str(prior_revision.id),
                            "reason": "historical_epistemic_class_excluded",
                        }
                    )
                    unknowns.append(
                        f"{projection.subject_ref}: prior revision is outside the "
                        "selected evidence policy"
                    )
                    continue
                prior_evidence = prior_evidence_by_revision.get(prior_revision.id, [])
                if not prior_evidence:
                    selection_excluded.append(
                        {
                            "projection_id": str(projection.id),
                            "subject_ref": projection.subject_ref,
                            "claim_id": str(prior_revision.id),
                            "reason": "historical_evidence_missing",
                        }
                    )
                    unknowns.append(
                        f"{projection.subject_ref}: prior revision lacks citable evidence"
                    )
                    continue
                prior_source_selectors = _source_selectors(
                    projection,
                    prior_revision,
                    prior_evidence,
                )
                (
                    prior_source_allowed,
                    prior_source_reason,
                    prior_weight,
                    prior_matched_sources,
                ) = _source_selection(prior_source_selectors, normalized_lens)
                if not prior_source_allowed:
                    selection_excluded.append(
                        {
                            "projection_id": str(projection.id),
                            "subject_ref": projection.subject_ref,
                            "claim_id": str(prior_revision.id),
                            "reason": f"historical_{prior_source_reason}",
                        }
                    )
                    unknowns.append(
                        f"{projection.subject_ref}: prior revision is outside the "
                        "selected source policy"
                    )
                    continue
                prior_record = {
                    "projection": projection,
                    "revision": prior_revision,
                    "citations": prior_evidence,
                    "weight": prior_weight,
                    "source_selectors": prior_source_selectors,
                    "authorized_contradiction_refs": authorized_prior_refs.get(
                        str(prior_revision.id), []
                    ),
                }
                prior_resolution = _resolve_conflict_group(
                    [prior_record],
                    conflict_policy=normalized_lens["conflicts"],
                    subject_ref=projection.subject_ref,
                    claim_type=prior_revision.claim_type,
                )
                selection_excluded.extend(prior_resolution["excluded"])
                contradictions.extend(prior_resolution["contradictions"])
                unknowns.extend(prior_resolution["unknowns"])
                denied = denied or prior_resolution["denied"]
                handled_conflict_revision_ids.update(prior_resolution["handled_ids"])
                if not prior_resolution["selected"]:
                    continue
                # A superseded revision is stale by definition. Apply the caller's
                # freshness contract before exposing it as historical context.
                if stale_behavior == "deny":
                    denied = True
                    selection_excluded.append(
                        {
                            "projection_id": str(projection.id),
                            "subject_ref": projection.subject_ref,
                            "claim_id": str(prior_revision.id),
                            "reason": "historical_stale_denied",
                        }
                    )
                    unknowns.append(f"{projection.subject_ref}: prior revision is stale and denied")
                    continue
                if len(live_reads) < max_live_reads:
                    live_reads.append(
                        {
                            "authority": projection.publisher_key,
                            "capability_key": f"read_{projection.object_type}",
                            "object_type": projection.object_type,
                            "canonical_id": projection.subject_ref,
                            "reason": "stale_copy",
                        }
                    )
                if stale_behavior == "require_live_readback":
                    selection_excluded.append(
                        {
                            "projection_id": str(projection.id),
                            "subject_ref": projection.subject_ref,
                            "claim_id": str(prior_revision.id),
                            "reason": "historical_live_readback_required",
                        }
                    )
                    unknowns.append(
                        f"{projection.subject_ref}: prior revision requires a live readback"
                    )
                    continue
                prior_claim = {
                    "claim_id": str(prior_revision.id),
                    "text": _accepted_claim_text(
                        prior_revision.payload, claim_type=prior_revision.claim_type
                    ),
                    "authority": (
                        f"accepted:{prior_revision.authority_key}"
                        f"@{prior_revision.authority_version}"
                    ),
                    "freshness": "stale",
                    "evidence_ids": [row["evidence_id"] for row in prior_evidence],
                    "epistemic_class": prior_revision.epistemic_class,
                    "valid_from": prior_revision.effective_at.isoformat(),
                    "context_dimensions": normalize_context_dimensions(
                        prior_revision.context_dimensions
                    ),
                    "selection_weight": prior_weight,
                    "valid_until": (
                        prior_revision.valid_until or current_revision.effective_at
                    ).isoformat(),
                }
                proposed_tokens = math.ceil(len(_canonical_json(prior_claim).encode("utf-8")) / 4)
                if token_count + proposed_tokens > max_tokens:
                    truncated = True
                    selection_excluded.append(
                        {
                            "projection_id": str(projection.id),
                            "subject_ref": projection.subject_ref,
                            "claim_id": str(prior_revision.id),
                            "reason": "context_budget_truncated",
                        }
                    )
                    break
                token_count += proposed_tokens
                claims.append(prior_claim)
                selection_included.append(
                    {
                        "projection_id": str(projection.id),
                        "claim_id": str(prior_revision.id),
                        "subject_ref": projection.subject_ref,
                        "reason": f"historical_{prior_dimension_reason}",
                        "matched_dimensions": prior_dimensions,
                        "matched_source_selectors": prior_matched_sources,
                        "weight": prior_weight,
                    }
                )
                evidence_ids = sorted(
                    {
                        *prior_claim["evidence_ids"],
                        *[
                            row["evidence_id"]
                            for row in current_evidence_by_revision.get(current_revision.id, [])
                        ],
                    }
                )
                for candidate_revision in (current_revision, prior_revision):
                    evidence_rows = (
                        current_evidence_by_revision.get(candidate_revision.id, [])
                        if candidate_revision.id == current_revision.id
                        else prior_evidence_by_revision.get(candidate_revision.id, [])
                    )
                    for evidence_row in evidence_rows:
                        relationship_evidence_by_id[evidence_row["evidence_id"]] = evidence_row
                relationships.append(
                    {
                        "from_id": str(current_revision.id),
                        "from_ref": f"{projection.subject_ref} current revision",
                        "relationship_type": "supersedes",
                        "to_id": str(prior_revision.id),
                        "to_ref": f"{projection.subject_ref} prior revision",
                        "evidence_ids": evidence_ids,
                    }
                )
        returned_source_selectors = {
            str(selector)
            for item in selection_included
            for selector in item.get("matched_source_selectors", [])
        }
        missing_required_sources = sorted(
            set(normalized_lens["sources"]["required"]) - returned_source_selectors
        )
        if missing_required_sources:
            denied = True
            unknowns.append(
                "Required profile sources are unavailable: " + ", ".join(missing_required_sources)
            )
            for item in selection_included:
                selection_excluded.append(
                    {
                        "projection_id": item["projection_id"],
                        "subject_ref": item["subject_ref"],
                        "claim_id": item["claim_id"],
                        "reason": "required_source_missing",
                    }
                )
            claims = []
            relationships = []
            relationship_evidence_by_id.clear()
            contradictions = []
            live_reads = []
            matched_subjects.clear()
            matched_anchor_refs.clear()
            matched_projections = []
            selection_included = []
            token_count = 0
        # Slice 1B: the articles section, budgeted after claims are final
        # (claims are budgeted first, so a long article cannot displace a
        # claim). Runs only when the section applies — a flag-off read makes
        # zero article queries — and the article rerank shares the read's
        # one deadline with the claim rerank. Article tokens count toward
        # the read's consumption but never flip the status logic: an article
        # left out is reported in `articles_omitted`, never silently.
        article_items: list[dict[str, Any]] = []
        articles_omitted = 0
        article_tokens_spent = 0
        article_judge_block: dict[str, Any] | None = None
        # A read denied for missing required sources returns nothing at all;
        # articles never partially rescue a wiped result.
        if articles_eligible and not missing_required_sources:
            article_candidates = recall_article_candidates(
                organization_id=context.organization_id,
                query=query,
            )
            article_order, article_judge_block = _judge_order_for(
                context,
                query=query,
                candidates=[candidate.as_rerank_candidate() for candidate in article_candidates],
                enabled=judge_flag,
                deadline=judge_deadline,
            )
            if article_order is not None:
                article_candidates = [article_candidates[index] for index in article_order]
            article_items, article_tokens_spent, articles_omitted = select_articles(
                article_candidates,
                max_context_tokens=max_tokens,
                tokens_used_by_claims=token_count,
            )
        matched_anchor_ids: set[str] = set()
        for anchor in normalized_anchors:
            anchor_id = anchor["canonical_id"]
            requested_refs = {
                f"{anchor['object_type']}:{anchor_id}".lower(),
                *anchor["external_ids"],
            }
            if anchor_id in matched_subjects or requested_refs & matched_anchor_refs:
                matched_anchor_ids.add(anchor_id)
                continue
            # The organization anchor defines the tenant boundary. A scoped lens
            # can validly return offering claims whose subjects are not the org ID.
            if anchor["object_type"] == "organization" and claims:
                matched_anchor_ids.add(anchor_id)
                continue
            unknowns.append(f"{anchor_id}: no accepted knowledge")
        unmatched_order_anchor = any(
            row["object_type"] == "order" and row["canonical_id"] not in matched_anchor_ids
            for row in normalized_anchors
        )
        if question_class == "current_state" and unmatched_order_anchor and not claims:
            denied = True
            unknowns = ["The requested order is unavailable or outside the authorized scope."]
        if truncated and not claims and token_count == 0:
            denied = True
            unknowns = [
                "The request exceeded the configured context budget before a "
                "verified result could be returned."
            ]
        status = (
            "denied"
            if denied and not claims
            else (
                "needs_live_readback"
                if live_reads
                else (
                    "truncated"
                    if truncated
                    else "partial" if unknowns or contradictions else "ready"
                )
            )
        )
        included_claim_ids = {
            item["claim_id"] for item in selection_included if item.get("claim_id")
        }
        excluded_claim_ids = {
            item["claim_id"] for item in selection_excluded if item.get("claim_id")
        }
        for record in selected_records:
            if str(record["revision"].id) in included_claim_ids | excluded_claim_ids:
                continue
            selection_excluded.append(
                {
                    "projection_id": str(record["projection"].id),
                    "subject_ref": record["projection"].subject_ref,
                    "claim_id": str(record["revision"].id),
                    "reason": "context_budget_truncated",
                }
            )
        population = {
            "matched_count": (
                len(claims) if query and not normalized_anchors else len(matched_anchor_ids)
            ),
            "coverage_denominator": len(normalized_anchors),
            "eligible_count": (
                # An anchorless read's eligible population is the authorized
                # active accepted base, not the subjects its wording happened
                # to match: a question that matches nothing is "0 of N", never
                # "0 of 0". Anchored reads keep their per-subject denominator.
                authorized_projection_candidates.count()
                if not normalized_anchors
                else len(matched_subjects)
            ),
        }
        evidence_by_id: dict[str, dict[str, Any]] = {}
        returned_revisions = list(
            AcceptedKnowledgeRevision.all_objects.filter(
                organization_id=context.organization_id,
                id__in=[claim["claim_id"] for claim in claims],
            ).select_related("candidate")
        )
        returned_evidence = _workspace_evidence_by_revision(returned_revisions)
        for revision in returned_revisions:
            for evidence_row in returned_evidence.get(revision.id, []):
                evidence_by_id[evidence_row["evidence_id"]] = {
                    key: evidence_row[key]
                    for key in (
                        "evidence_id",
                        "source_type",
                        "source_ref",
                        "observed_at",
                    )
                }
        evidence_by_id.update(relationship_evidence_by_id)
        selection = {
            "schema_version": "knowledge-selection.v1",
            "context_profile_ref": context_profile_ref,
            "context_profile_revision": context_profile_revision,
            "lens_hash": _sha256(normalized_lens),
            "selected_dimensions": normalized_lens["dimensions"]["include"],
            "excluded_dimensions": normalized_lens["dimensions"]["exclude"],
            "inherit_unscoped": normalized_lens["dimensions"]["inherit_unscoped"],
            "source_rules": normalized_lens["sources"],
            "conflict_policy": normalized_lens["conflicts"],
            "considered_count": len(projections),
            "included_count": len(selection_included),
            "excluded_count": len(selection_excluded),
            "included": selection_included,
            "excluded": selection_excluded,
            "missing_required_sources": missing_required_sources,
            "anchor_refs": sorted(anchor_ref_set),
        }
        selection["selection_hash"] = _sha256(selection)
        result = {
            "status": status,
            "as_of": as_of.isoformat(),
            "population": population,
            "claims": claims,
            "relationships": relationships,
            "contradictions": contradictions,
            "unknowns": unknowns,
            "live_read_requirements": live_reads,
            "evidence": list(evidence_by_id.values()),
            "selection": selection,
        }
        # Slice 1B: the articles section rides the stored result payload and
        # replays verbatim on a repeated request id, exactly as claims do.
        if articles_eligible and not missing_required_sources:
            result["articles"] = article_items
            result["articles_omitted"] = articles_omitted
        # Assembled after `selection` and before the receipt, so the version
        # identity is part of the stored result payload and of the receipt's
        # `result_hash`: the exact versions a caller is shown are the versions
        # the receipt attests to.
        result["version_identity"] = _version_identity(
            context,
            using=knowledge_alias,
            profile_ref=context_profile_ref,
            profile_revision=context_profile_revision,
            result=result,
        )
        consumption = {
            "objects": len(claims),
            "depth": 0,
            "live_reads": 0,
            "live_read_requirements": len(live_reads),
            # Claims plus articles: article tokens are context tokens the
            # read spent, inside the same max_context_tokens cap.
            "context_tokens": token_count + article_tokens_spent,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "cost_usd": 0.0,
        }
        operational_metadata = {
            "context_profile_ref": context_profile_ref,
            "context_profile_revision": context_profile_revision,
            "consumer_surface": consumer_surface,
            "intent": intent,
            "evidence_policy_key": str(evidence_policy.get("policy_key") or "accepted_only"),
            "evidence_policy_version": str(evidence_policy.get("policy_version") or "v1"),
            "selection_hash": selection["selection_hash"],
        }
        merged_judge_block = merge_article_judge_block(judge_block, article_judge_block)
        if merged_judge_block is not None:
            operational_metadata["judge"] = merged_judge_block
        row = _record_result(
            context,
            bind_access_grants=True,
            operation="operational_context",
            request_hash=request_hash,
            result=result,
            started=started,
            status=(
                KnowledgeAccessReceipt.Status.DENIED
                if status == "denied"
                else (
                    KnowledgeAccessReceipt.Status.TRUNCATED
                    if truncated
                    else KnowledgeAccessReceipt.Status.SUCCEEDED
                )
            ),
            object_count=len(claims),
            requested_budgets=dict(budgets),
            enforced_budgets={
                "max_depth": max_depth,
                "max_objects": max_objects,
                "max_live_reads": max_live_reads,
                "max_context_tokens": max_tokens,
                "max_latency_ms": max_latency_ms,
                "max_cost_usd": max_cost_usd,
            },
            consumption=consumption,
            metadata=operational_metadata,
        )
        result["receipt"] = _operational_receipt(row, result)
    return result


def _outcome_observation_for_key(
    context: KnowledgeRequestContext, idempotency_key: str
) -> KnowledgeOutcomeObservation | None:
    return KnowledgeOutcomeObservation.all_objects.filter(
        organization_id=context.organization_id,
        idempotency_key=idempotency_key,
    ).first()


def observe_outcome(
    context: KnowledgeRequestContext,
    *,
    registry: OrganizationKnowledgeRegistry,
    configuration: OrganizationRegistryConfiguration,
    observer_key: str,
    authoritative_outcome_ref: str,
    idempotency_key: str,
    occurred_at: datetime,
    payload: Mapping[str, Any],
    action_receipt_ref: str = "",
    context_receipt_ref: str = "",
    subject: Mapping[str, Any] | None = None,
    observation_kind: str = "",
    execution: Mapping[str, Any] | None = None,
    correlation_id: str = "",
    causation_id: str = "",
    observed_at: datetime | None = None,
    evidence_refs: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Persist an outcome ledger observation without activating knowledge."""

    _validate_context(context, write=True)
    if str(configuration.organization_id) != str(context.organization_id):
        raise KnowledgeServiceError("registry configuration organization mismatch")
    occurred_at = _parse_observed_at(occurred_at)
    if not isinstance(payload, Mapping):
        raise KnowledgeServiceError("outcome payload must be an object")
    idempotency_key = _normalize(idempotency_key, "idempotency_key", max_length=255)
    registry_result = registry.observe_outcome(
        configuration=configuration,
        observer_key=observer_key,
        authoritative_outcome_ref=authoritative_outcome_ref,
        idempotency_key=idempotency_key,
    )
    request_hash = _request_hash(
        "observe_outcome",
        registry_result,
        occurred_at.isoformat(),
        payload,
        action_receipt_ref,
        context_receipt_ref,
        dict(subject or {}),
        observation_kind,
        dict(execution or {}),
        correlation_id,
        causation_id,
        observed_at.isoformat() if observed_at else None,
        list(evidence_refs),
    )
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        replay = _existing_replay(context, operation="observe_outcome", request_hash=request_hash)
        if replay is not None:
            return _with_receipt(*replay)
        previous = _outcome_observation_for_key(context, idempotency_key)
        if previous is not None and previous.request_hash != request_hash:
            raise KnowledgeIdempotencyConflict("outcome observation mismatch")
        observation_fields = dict(
            organization_id=context.organization_id,
            observer_key=registry_result["observer_key"],
            observer_version=registry_result["observer_version"],
            authoritative_ledger=registry_result["authoritative_ledger"],
            authoritative_outcome_ref=registry_result["authoritative_outcome_ref"],
            subject=dict(subject or {}),
            observation_kind=str(observation_kind or "").strip(),
            execution=dict(execution or {}),
            correlation_id=str(correlation_id or "").strip(),
            causation_id=str(causation_id or "").strip(),
            action_receipt_ref=str(action_receipt_ref or "").strip(),
            context_receipt_ref=str(context_receipt_ref or "").strip(),
            occurred_at=occurred_at,
            observed_at=_parse_observed_at(observed_at or occurred_at),
            evidence_refs=list(evidence_refs),
            payload=dict(payload),
            payload_hash=_sha256(payload),
            request_hash=request_hash,
            idempotency_key=idempotency_key,
            activates_knowledge=False,
        )
        observation = previous
        if observation is None:
            try:
                with transaction.atomic(using=knowledge_alias):
                    observation = KnowledgeOutcomeObservation.all_objects.create(
                        **observation_fields
                    )
            except IntegrityError as exc:
                observation = _concurrent_winner(
                    exc,
                    constraint_name="org_knowledge_outcome_idempotency_uniq",
                    lookup=lambda: _outcome_observation_for_key(context, idempotency_key),
                )
                if observation is None:
                    raise
                if observation.request_hash != request_hash:
                    raise KnowledgeIdempotencyConflict("outcome observation mismatch") from exc
                # The winner may have used this request_id; replay its receipt
                # exactly as a sequential retry would.
                replay = _existing_replay(
                    context, operation="observe_outcome", request_hash=request_hash
                )
                if replay is not None:
                    return _with_receipt(*replay)
        record_effect_from_observation(
            organization_id=context.organization_id,
            observation=observation,
            actor_ref=str(context.actor_id or ""),
            label=_workspace_action_label(
                str(observation.payload.get("action_key") or "")
                if isinstance(observation.payload, Mapping)
                else ""
            ),
            using=knowledge_alias,
        )
        result = {
            "observation_id": str(observation.id),
            "authoritative_ledger": observation.authoritative_ledger,
            "authoritative_outcome_ref": observation.authoritative_outcome_ref,
            "activates_knowledge": False,
        }
        row = _record_result(
            context,
            operation="observe_outcome",
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=1,
        )
    return _with_receipt(result, row)


from .derivation import compile_candidate, replay_candidate_derivation  # noqa: E402
from .identity_access import (  # noqa: E402
    _access_policy_for_publication,
    _authorized_projections,
    decide_identity_review,
    publish_access_policy,
    resolve_identity_projection,
    resolve_order_anchor_from_crm_deal,
    revise_identity_projection,
)
from .maintenance import cleanup_expired  # noqa: E402

__all__ = [
    "CandidateCompiler",
    "KnowledgeCursorStale",
    "accepted_claim_detail",
    "accepted_workspace_summary",
    "browse_accepted",
    "browse_accepted_page",
    "compare_accepted_profiles",
    "compile_candidate",
    "cleanup_expired",
    "decide_identity_review",
    "publish_access_policy",
    "resolve_order_anchor_from_crm_deal",
    "replay_candidate_derivation",
    "resolve_identity_projection",
    "revise_identity_projection",
    "evidence_accepted",
    "expand",
    "invalidate_accepted_for_tombstone",
    "observe_outcome",
    "operational_context",
    "publish_accepted",
    "reject_candidate",
    "resolve_accepted",
    "retract_accepted",
]
