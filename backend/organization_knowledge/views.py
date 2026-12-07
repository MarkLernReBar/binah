"""Authenticated operator API for the Organization Knowledge workspace."""

from __future__ import annotations

import uuid
import zipfile
from datetime import datetime, time, timedelta
from typing import Any, Mapping, Sequence

from django.core import signing
from django.http import StreamingHttpResponse
from django.db import connections, transaction
from django.db.models import Count, Exists, Max, OuterRef, Q
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from task_outbox.enqueue import PendingCapacityExceeded, RequestHashCollisionError
from tenancy.connection_manager import current_tenant_db_alias
from users.command_center_service import (
    find_active_membership_summary,
    list_active_membership_summaries,
    resolve_active_membership_admin_authority,
)
from users.access_roles import normalize_platform_role, resolve_actor_platform_role
from users.permissions import VIEWER_ROLE, IsOrganizationAdmin, IsOrganizationMember

from .access_grants import (
    KnowledgeGrantAssignmentStale,
    access_grant_catalog,
    decide_access_grant,
    effective_access_grants,
    member_grant_assignments,
)
from .context_profile_lenses import resolve_context_profile_lens
from .judgment_triage import route_identity_reviews, triage_candidates
from .governance_models import KnowledgeIdentityProjection, KnowledgeIdentityRevision
from .lifecycle import (
    KnowledgeCorrectionOwnerRequired,
    KnowledgeCurrentRevisionConflict,
    KnowledgeCursorStale,
    _accepted_claim_text,
    _accepted_revision_is_authorized,
    _proposal_claim_text,
    _visible_relationship_queryset,
    _workspace_evidence_row,
    _workspace_projection_queryset,
    operational_outcome_aggregate,
    operational_outcome_revisions,
    accepted_claim_detail,
    accepted_claim_review_detail,
    accepted_workspace_summary,
    browse_accepted_page,
    browse_conflicts_page,
    compare_accepted_profiles,
    correct_accepted,
    decide_identity_review,
    publish_accepted,
    reject_candidate,
    retract_accepted,
)
from .models import (
    AcceptedKnowledgeInvalidation,
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRetraction,
    AcceptedKnowledgeRevision,
    KnowledgeAccessReceipt,
    KnowledgeCandidate,
    KnowledgeEvidence,
    served_claim_ids_for,
)
from .okf import (
    OKF_MAX_BUNDLE_BYTES,
    OkfProfileError,
    ingest_okf_drop,
)
from .okf.brain_ingest import ingest_brain_drop
from .open_loops import open_loops_page, parse_open_loops_limit
from .registries import (
    KnowledgeRecoveryUnavailable,
    KnowledgeRegistryError,
    OrganizationRegistryConfiguration,
    knowledge_registry,
)
from .services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeAuthorizationError,
    KnowledgeIdempotencyConflict,
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bound_tenant_read,
    _sha256,
)
from ._wiki_catalog_queries import scoped
from .wiki import (
    ARTICLE_KEY_PREFIX,
    NEIGHBORHOOD_MAX_DEPTH,
    NEIGHBORHOOD_NODE_CAP,
    WIKI_BACKLINK_LIMIT,
    WIKI_INDEX_PAGE_LIMIT,
    _parse_subject_key,
    _require_snapshot,
    _snapshot_node_by_subject_key,
    graph_neighborhood,
    propose_correction,
    resolve_subject_address,
    wiki_backlinks,
    wiki_index,
    wiki_page,
)
from .wiki_articles import (
    ArticleConflictError,
    ArticleValidationError,
    article_page_envelope,
    diff_article_revisions,
    find_active_article,
    list_article_revisions,
    read_article_revision,
    restore_article_revision,
    save_article,
)
from .wiki_export import (
    WikiExportLimitError,
    WikiExportRateLimited,
    build_wiki_export,
    selected_export_kinds,
)

#: The optional `sections` values, as tab intents. A tab names what it renders, and
#: the server decides which payload keys that implies, so a caller cannot request a
#: dependent key without its base (for example relationships without claims, which
#: would look like a real "no links"). Absent means ``all``, the body this endpoint
#: has always returned.
WORKSPACE_SECTIONS: dict[str, frozenset[str]] = {
    "profiles": frozenset(),
    "sources": frozenset({"sources"}),
    "explore": frozenset({"claims", "relationships"}),
    "all": frozenset(
        {"summary", "claims", "candidates", "sources", "relationships", "evolution"}
    ),
}
_WORKSPACE_SECTION_VALUES = ", ".join(sorted(WORKSPACE_SECTIONS))

_REVIEW_CURSOR_SALT = "organization_knowledge.review.v1"
_ACCESS_GRANT_CURSOR_SALT = "organization_knowledge.access-grants.v1"
_EXPECTED_UNSET = object()


def _organization(request):
    profile = getattr(request.user, "profile", None)
    return getattr(profile, "organization", None)


def _with_article_capability(request, payload):
    """Stamp ``can_edit`` on a ``wiki_article`` envelope.

    Same rule ``IsOrganizationMember`` enforces on a write: any resolved role
    except viewer may save. The server still refuses a viewer's PUT/restore;
    this only lets the page say so before the user types a draft.
    """
    if not isinstance(payload, Mapping) or payload.get("kind") != "wiki_article":
        return payload
    role = resolve_actor_platform_role(
        actor=request.user, organization=_organization(request)
    )
    can_edit = role is not None and normalize_platform_role(role) != VIEWER_ROLE
    return {**payload, "can_edit": can_edit}


def _request_context(
    request,
    *,
    operation: str,
    write: bool = False,
    request_id: str = "",
) -> KnowledgeRequestContext:
    organization = _organization(request)
    return KnowledgeRequestContext._build(
        organization=organization,
        actor_id=getattr(request.user, "id", None) or request.user.get_username(),
        permission_scope=(WRITE_PERMISSION if write else READ_PERMISSION,),
        purpose="Use the Organization Knowledge operator workspace.",
        request_id=request_id or f"knowledge-workspace:{operation}:{uuid.uuid4()}",
        access_grants=effective_access_grants(
            organization=organization,
            actor=request.user,
        ),
    )


def _member_summary(row) -> dict[str, Any]:
    return {
        "member_id": str(row.membership_id),
        "display_name": row.display_name,
        "email": row.email,
        "role_label": row.role_label,
    }


def _access_grant_cursor(
    cursor: str,
    *,
    organization_id: Any,
    search: str,
) -> uuid.UUID | None:
    if not cursor:
        return None
    try:
        payload = signing.loads(cursor, salt=_ACCESS_GRANT_CURSOR_SALT)
    except signing.BadSignature as exc:
        raise KnowledgeServiceError("invalid access grant cursor") from exc
    scope_hash = _sha256({"organization_id": str(organization_id), "search": search})
    if not isinstance(payload, Mapping) or payload.get("scope_hash") != scope_hash:
        raise KnowledgeServiceError("access grant cursor does not match this request")
    try:
        return uuid.UUID(str(payload.get("after_member_id")))
    except (TypeError, ValueError) as exc:
        raise KnowledgeServiceError("invalid access grant cursor") from exc


def _access_grant_next_cursor(
    *,
    organization_id: Any,
    search: str,
    after_member_id: Any,
) -> str:
    return signing.dumps(
        {
            "version": 1,
            "scope_hash": _sha256({"organization_id": str(organization_id), "search": search}),
            "after_member_id": str(after_member_id),
        },
        salt=_ACCESS_GRANT_CURSOR_SALT,
        compress=True,
    )


def _registry_configuration(organization_id: Any) -> OrganizationRegistryConfiguration:
    collections = (
        knowledge_registry.providers,
        knowledge_registry.publishers,
        knowledge_registry.authorities,
        knowledge_registry.observers,
    )
    versions = {
        key: contract.version for collection in collections for key, contract in collection.items()
    }
    keys = set(versions)
    return OrganizationRegistryConfiguration(
        organization_id=str(organization_id),
        provider_keys=tuple(sorted(knowledge_registry.providers)),
        publisher_keys=tuple(sorted(knowledge_registry.publishers)),
        authority_keys=tuple(sorted(knowledge_registry.authorities)),
        observer_keys=tuple(sorted(knowledge_registry.observers)),
        version_pins=tuple((key, versions[key]) for key in sorted(keys)),
    )


def _claim_text(
    payload: Any, *, claim_type: str = "", correcting_current: bool = False
) -> str:
    """Proposal headline projection, mirroring PR #1864's closed UI copy model."""

    return _proposal_claim_text(
        payload, claim_type=claim_type, correcting_current=correcting_current
    )


def _pending_candidate_queryset(
    context: KnowledgeRequestContext, *, live: bool = False
):
    from .reflection_dependencies import (
        unavailable_candidate_id_list,
        unavailable_candidate_ids,
    )

    accepted = (
        scoped(AcceptedKnowledgeRevision, context)
        .filter(candidate_id=OuterRef("pk"))
        .order_by()
    )
    grants = list(context.access_grants)
    grant_covered = Q(required_access_grants=[]) | Q(
        required_access_grants__contained_by=grants
    )
    # Both probes read FORCE-ROW-LEVEL-SECURITY tables eagerly inside a helper
    # that views invoke both inside ``_bind_database_scope`` (``open_loops_page``)
    # and outside one (``KnowledgeWorkspaceView``, ``_candidate_page``,
    # ``_source_rows``). Wrapping them in ``_bound_tenant_read`` takes the
    # zero-cost passthrough leg when already bound and binds ``app.org_id`` +
    # the tenant-db token when unbound so ``has_unauthorized_projection`` and
    # ``rejected_ids`` can never fail open under ``NOBYPASSRLS``.
    with _bound_tenant_read(context.organization_id):
        rejected_ids = [
            str(value)
            for value in scoped(KnowledgeAccessReceipt, context)
            .filter(
                operation="reject_candidate",
                status=KnowledgeAccessReceipt.Status.SUCCEEDED,
            )
            .values_list("metadata__candidate_id", flat=True)
            if value
        ]
        has_unauthorized_projection = (
            True
            if live
            else scoped(AcceptedKnowledgeProjection, context)
            .exclude(grant_covered)
            .exists()
        )
    queryset = scoped(KnowledgeCandidate, context).filter(~Exists(accepted))
    if live:
        queryset = queryset.exclude(id__in=unavailable_candidate_ids(context))
    else:
        unavailable_ids = unavailable_candidate_id_list(context)
        if unavailable_ids:
            queryset = queryset.exclude(id__in=unavailable_ids)
    if rejected_ids:
        queryset = queryset.exclude(id__in=rejected_ids)
    if not has_unauthorized_projection:
        return queryset
    matching_projections = (
        scoped(AcceptedKnowledgeProjection, context)
        .filter(
            subject_ref=OuterRef("subject_ref"),
            object_type=OuterRef("source_revision__knowledge_object__object_type"),
        )
        .order_by()
    )
    unauthorized_matching = matching_projections.exclude(grant_covered)
    authorized_matching = matching_projections.filter(grant_covered)
    return queryset.filter(
        ~Exists(unauthorized_matching) | Exists(authorized_matching)
    )


def _triage_possible_conflicts(annotation) -> dict[str, Any] | None:
    """Conflict-screen ids for a candidate review row, or ``None`` when absent.

    Additive only: a row whose annotation carries no conflict screen keeps
    today's exact ``triage`` shape (no new key), so existing clients see no
    change. ``count`` is the number of decisive peer conflicts and
    ``projection_ids`` the accepted claims they point at.
    """
    detail = getattr(annotation, "detail", None)
    conflicts = detail.get("possible_conflicts") if isinstance(detail, dict) else None
    if not isinstance(conflicts, list) or not conflicts:
        return None
    projection_ids = [
        str(item["projection_id"])
        for item in conflicts
        if isinstance(item, dict) and item.get("projection_id")
    ]
    if not projection_ids:
        return None
    return {"count": len(projection_ids), "projection_ids": projection_ids}


def _candidate_rows(
    context: KnowledgeRequestContext,
    candidates: Sequence[KnowledgeCandidate] | None = None,
    *,
    can_decide: bool = False,
) -> list[dict[str, Any]]:
    organization_id = context.organization_id
    rows: list[dict[str, Any]] = []
    if candidates is None:
        candidates = list(
            _pending_candidate_queryset(context)
            .select_related("source_revision", "source_revision__knowledge_object")
            .order_by("-created_at", "id")[:100]
        )
    from .reflection_dependencies import candidate_source_ids
    candidate_sources = candidate_source_ids(candidates)
    source_revision_ids = {source_id for ids in candidate_sources.values() for source_id in ids}
    evidence_by_revision: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for item in (
        KnowledgeEvidence.all_objects.filter(
            organization_id=organization_id,
            revision_id__in=source_revision_ids,
        )
        .select_related("revision")
        .order_by("revision_id", "observed_at", "id")
    ):
        evidence_by_revision.setdefault(item.revision_id, []).append(_workspace_evidence_row(item))
    projection_rows = list(
        AcceptedKnowledgeProjection.all_objects.filter(
            organization_id=organization_id,
            subject_ref__in=[candidate.subject_ref for candidate in candidates],
            object_type__in=[
                candidate.source_revision.knowledge_object.object_type for candidate in candidates
            ],
        )
    )
    projection_by_identity = {(row.subject_ref, row.object_type): row for row in projection_rows}
    current_revision_ids = [
        row.current_revision_id for row in projection_rows if row.current_revision_id
    ]
    current_by_id = {
        row.id: row
        for row in AcceptedKnowledgeRevision.all_objects.filter(
            organization_id=organization_id,
            id__in=current_revision_ids,
        )
    }
    from .models import KnowledgeCandidateInput
    reflection_sources = {}
    reflected_ids = [candidate.id for candidate in candidates
                     if candidate.compiler_key == "organization_knowledge_reflection"]
    if reflected_ids:
        for candidate_id, role, source_id in KnowledgeCandidateInput.all_objects.filter(
            organization_id=organization_id, candidate_id__in=reflected_ids,
        ).values_list("candidate_id", "role", "accepted_revision__candidate__source_revision_id"):
            reflection_sources.setdefault(candidate_id, {}).setdefault(role, set()).add(source_id)
    for candidate in candidates:
        claim_contract = knowledge_registry.claim_types.get(candidate.claim_type)
        source = candidate.source_revision.knowledge_object
        projection = projection_by_identity.get((candidate.subject_ref, source.object_type))
        current = current_by_id.get(projection.current_revision_id) if projection else None
        current_claim = None
        if projection is not None and current is not None:
            current_claim = {
                "claim_id": str(current.id),
                "projection_id": str(projection.id),
                "claim_type": current.claim_type,
                "subject_ref": projection.subject_ref,
                "text": _accepted_claim_text(
                    current.payload, claim_type=current.claim_type
                ),
                "revision_number": current.revision_number,
            }
        reflection = None
        if candidate.compiler_key == "organization_knowledge_reflection":
            reflection = {key: candidate.payload.get(key) for key in (
                "kind", "as_of", "supporting_input_count", "opposing_input_count",
                "unknowns", "proposed_next_step", "coverage",
            )}
            for role in ("supporting", "opposing"):
                source_ids = reflection_sources.get(candidate.id, {}).get(role, ())
                reflection[f"{role}_evidence"] = [
                    item for source_id in set(source_ids)
                    for item in evidence_by_revision.get(source_id, [])
                ]
        rows.append(
            {
                "reflection": reflection,
                "id": str(candidate.id),
                "claim_type": candidate.claim_type,
                "subject_ref": candidate.subject_ref,
                "text": _claim_text(
                    candidate.payload,
                    claim_type=candidate.claim_type,
                    correcting_current=current_claim is not None,
                ),
                "epistemic_class": candidate.epistemic_class,
                "context_dimensions": candidate.context_dimensions,
                "created_at": candidate.created_at.isoformat(),
                "compiler": {
                    "key": candidate.compiler_key,
                    "version": candidate.compiler_version,
                    "kind": candidate.compiler_kind,
                },
                "risk": getattr(claim_contract, "risk_class", "unknown"),
                "source": {
                    "provider_key": source.provider_key,
                    "object_type": source.object_type,
                    "source_ref": source.source_ref,
                    "revision_id": str(candidate.source_revision_id),
                },
                "evidence": [item for source_id in candidate_sources[candidate.id]
                             for item in evidence_by_revision.get(source_id, [])],
                "current_claim": current_claim,
                "allowed_actions": (
                    [
                        "correct" if current_claim is not None else "accept",
                        "reject",
                    ]
                    if can_decide
                    else []
                ),
                "decision_href": (
                    f"/api/v1/organization-knowledge/candidates/{candidate.id}/decision/"
                ),
            }
        )
    if rows:
        from .judgment_triage import latest_candidate_labels

        labels = latest_candidate_labels(
            context, [candidate.id for candidate in candidates or []]
        ) if candidates else {}
        for row in rows:
            annotation = labels.get(str(row["id"]))
            row["triage"] = (
                {
                    "label": annotation.label,
                    "priority_rank": annotation.priority_rank,
                    "annotated_at": annotation.created_at.isoformat(),
                }
                if annotation is not None
                else None
            )
            conflicts = _triage_possible_conflicts(annotation)
            if annotation is not None and conflicts is not None:
                row["triage"]["possible_conflicts"] = conflicts
    return rows


def _review_cursor_offset(
    cursor: str,
    *,
    scope_hash: str,
    set_hash: str,
    count: int,
) -> int:
    if not cursor:
        return 0
    try:
        payload = signing.loads(cursor, salt=_REVIEW_CURSOR_SALT)
    except signing.BadSignature as exc:
        raise KnowledgeServiceError("invalid review cursor") from exc
    if not isinstance(payload, Mapping) or payload.get("scope_hash") != scope_hash:
        raise KnowledgeServiceError("review cursor does not match this request")
    if payload.get("set_hash") != set_hash:
        raise KnowledgeCursorStale("review set changed; restart from the first page")
    offset = payload.get("offset")
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= count:
        raise KnowledgeServiceError("invalid review cursor")
    return offset


def _review_next_cursor(*, offset: int, scope_hash: str, set_hash: str) -> str:
    return signing.dumps(
        {"version": 1, "offset": offset, "scope_hash": scope_hash, "set_hash": set_hash},
        salt=_REVIEW_CURSOR_SALT,
        compress=True,
    )


def _candidate_page(
    context: KnowledgeRequestContext,
    *,
    search: str,
    page_size: int,
    cursor: str,
    can_decide: bool,
    reflection_only: bool = False,
) -> dict[str, Any]:
    queryset = _pending_candidate_queryset(context).select_related(
        "source_revision", "source_revision__knowledge_object"
    )
    if reflection_only:
        queryset = queryset.filter(compiler_key="organization_knowledge_reflection")
    if search:
        queryset = queryset.filter(
            Q(subject_ref__icontains=search)
            | Q(claim_type__icontains=search)
            | Q(source_revision__knowledge_object__source_ref__icontains=search)
        )
    queryset = queryset.order_by("-created_at", "id")
    identity_rows = list(queryset.values_list("id", "candidate_hash"))
    set_hash = _sha256([[str(row_id), candidate_hash] for row_id, candidate_hash in identity_rows])
    scope_hash = _sha256(
        {
            "organization_id": str(context.organization_id),
            "actor_id": context.actor_id,
            "access_grants": list(context.access_grants),
            "search": search,
            "reflection_only": reflection_only,
            "page_size": page_size,
        }
    )
    offset = _review_cursor_offset(
        cursor,
        scope_hash=scope_hash,
        set_hash=set_hash,
        count=len(identity_rows),
    )
    page_ids = [row_id for row_id, _hash in identity_rows[offset : offset + page_size]]
    by_id = {row.id: row for row in queryset.filter(id__in=page_ids)}
    ordered = [by_id[row_id] for row_id in page_ids if row_id in by_id]
    rows = _candidate_rows(context, ordered, can_decide=can_decide)
    next_offset = offset + len(rows)
    has_more = next_offset < len(identity_rows)
    return {
        "candidates": rows,
        "pagination": {
            "count": len(identity_rows),
            "returned_count": len(rows),
            "page_size": page_size,
            "has_more": has_more,
            "next_cursor": (
                _review_next_cursor(
                    offset=next_offset,
                    scope_hash=scope_hash,
                    set_hash=set_hash,
                )
                if has_more
                else ""
            ),
        },
    }


def _identity_subject_key(subject: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    authority = subject.get("authority")
    if not isinstance(authority, Mapping):
        authority = {}
    return (
        str(subject.get("object_type") or ""),
        str(subject.get("canonical_id") or ""),
        str(authority.get("authority_type") or ""),
        str(authority.get("authority_key") or ""),
        str(authority.get("authority_ref") or ""),
    )


def _identity_review_receipts(organization_id) -> list[KnowledgeAccessReceipt]:
    decision_receipts = list(
        KnowledgeAccessReceipt.all_objects.filter(
            organization_id=organization_id,
            operation__in=("merge_identity", "split_identity"),
            status=KnowledgeAccessReceipt.Status.SUCCEEDED,
        ).order_by("created_at", "id")
    )
    valid_decision_receipts = []
    decided_review_ids: set[str] = set()
    for row in decision_receipts:
        expected_disposition = "merged" if row.operation == "merge_identity" else "split"
        if (
            not isinstance(row.result_payload, Mapping)
            or row.result_payload.get("disposition") != expected_disposition
            or (row.result_hash and row.result_hash != _sha256(row.result_payload))
        ):
            continue
        valid_decision_receipts.append(row)
        review_receipt_id = row.metadata.get("review_receipt_id")
        if review_receipt_id:
            decided_review_ids.add(str(review_receipt_id))
    candidates = list(
        KnowledgeAccessReceipt.all_objects.filter(
            organization_id=organization_id,
            operation="resolve_identity",
            status=KnowledgeAccessReceipt.Status.SUCCEEDED,
        ).order_by("created_at", "id")
    )
    candidates = [
        row
        for row in candidates
        if str(row.id) not in decided_review_ids
        and isinstance(row.result_payload, Mapping)
        and row.result_payload.get("disposition") in {"ambiguous", "review_required"}
        and (not row.result_hash or row.result_hash == _sha256(row.result_payload))
    ]
    merge_receipts = [row for row in valid_decision_receipts if row.operation == "merge_identity"]
    reversed_revision_ids = set(
        KnowledgeIdentityRevision.all_objects.filter(
            organization_id=organization_id,
            reversal_of_id__isnull=False,
        ).values_list("reversal_of_id", flat=True)
    )
    for row in merge_receipts:
        revision_id = row.result_payload.get("identity_revision_id")
        try:
            revision_uuid = uuid.UUID(str(revision_id))
        except (TypeError, ValueError):
            continue
        if revision_uuid not in reversed_revision_ids:
            candidates.append(row)
    return sorted(candidates, key=lambda row: (row.created_at, row.id), reverse=True)


def _identity_review_row(
    organization_id,
    receipt: KnowledgeAccessReceipt,
) -> dict[str, Any] | None:
    payload = receipt.result_payload
    if not isinstance(payload, Mapping):
        return None
    if receipt.operation == "resolve_identity":
        subjects = [
            candidate.get("subject")
            for candidate in payload.get("candidates", [])
            if isinstance(candidate, Mapping) and isinstance(candidate.get("subject"), Mapping)
        ]
        raw_evidence = [
            evidence
            for candidate in payload.get("candidates", [])
            if isinstance(candidate, Mapping)
            for evidence in candidate.get("evidence_refs", [])
            if isinstance(evidence, Mapping)
        ]
        status_value = str(payload.get("disposition") or "review_required")
        reversal_revision_id = ""
    else:
        revision_id = str(payload.get("identity_revision_id") or "")
        revision = KnowledgeIdentityRevision.all_objects.filter(
            organization_id=organization_id,
            id=revision_id,
            event_type=KnowledgeIdentityRevision.EventType.MERGED,
        ).first()
        if revision is None:
            return None
        subjects = [row for row in revision.before_subjects if isinstance(row, Mapping)]
        raw_evidence = [row for row in revision.evidence_refs if isinstance(row, Mapping)]
        status_value = "reversible"
        reversal_revision_id = str(revision.id)
    subject_keys = {_identity_subject_key(subject) for subject in subjects}
    projections = list(
        KnowledgeIdentityProjection.all_objects.filter(
            organization_id=organization_id,
            object_type__in={key[0] for key in subject_keys},
            canonical_id__in={key[1] for key in subject_keys},
        ).order_by("canonical_id", "id")
    )
    projection_by_key = {
        _identity_subject_key(
            {
                "object_type": row.object_type,
                "canonical_id": row.canonical_id,
                "authority": row.authority,
            }
        ): row
        for row in projections
    }
    ordered_projections = [
        projection_by_key[key]
        for key in (_identity_subject_key(subject) for subject in subjects)
        if key in projection_by_key
    ]
    evidence_ids = {str(row.get("evidence_id")) for row in raw_evidence if row.get("evidence_id")}
    evidence_rows = {
        str(row.id): row
        for row in KnowledgeEvidence.all_objects.filter(
            organization_id=organization_id,
            id__in=evidence_ids,
        )
    }
    evidence = [
        {
            "evidence_id": evidence_id,
            "source_type": evidence_rows[evidence_id].source_type,
            "source_ref": evidence_rows[evidence_id].source_ref,
            "observed_at": evidence_rows[evidence_id].observed_at.isoformat(),
        }
        for evidence_id in sorted(evidence_rows)
    ]
    identities = [
        {
            "identity_id": str(row.id),
            "current_revision_id": str(row.current_revision_id or ""),
            "object_type": row.object_type,
            "canonical_id": row.canonical_id,
            "authority": dict(row.authority or {}),
            "identifiers": dict(row.identifiers or {}),
            "status": row.status,
        }
        for row in ordered_projections
    ]
    expected = {row["identity_id"]: row["current_revision_id"] for row in identities}
    allowed_actions = []
    if receipt.operation == "resolve_identity" and len(identities) >= 2:
        allowed_actions.append(
            {
                "decision": "merge",
                "selected_identity_ids": [row["identity_id"] for row in identities],
                "selected_evidence_ids": [row["evidence_id"] for row in evidence],
                "expected_revision_ids": expected,
                "survivor_identity_id": identities[0]["identity_id"],
            }
        )
    elif receipt.operation == "merge_identity" and identities:
        allowed_actions.append(
            {
                "decision": "reverse",
                "selected_identity_ids": [row["identity_id"] for row in identities],
                "selected_evidence_ids": [row["evidence_id"] for row in evidence],
                "expected_revision_ids": expected,
                "reversal_of_identity_revision_id": reversal_revision_id,
            }
        )
    lineage = [
        {
            key: item[key]
            for key in (
                "identity_revision_id",
                "event_type",
                "effective_at",
                "reversible",
                "reversal_of_identity_revision_id",
            )
            if key in item
        }
        for item in payload.get("lineage", [])
        if isinstance(item, Mapping)
    ]
    return {
        "id": str(receipt.id),
        "status": status_value,
        "receipt": {
            "receipt_id": str(receipt.id),
            "request_id": receipt.request_id,
            "created_at": receipt.created_at.isoformat(),
        },
        "identities": identities,
        "evidence": evidence,
        "lineage": lineage,
        "allowed_actions": allowed_actions,
    }


def _identity_review_page(
    context: KnowledgeRequestContext,
    *,
    page_size: int,
    cursor: str,
) -> dict[str, Any]:
    receipts = _identity_review_receipts(context.organization_id)
    set_hash = _sha256([[str(row.id), row.result_hash, row.operation] for row in receipts])
    scope_hash = _sha256(
        {
            "organization_id": str(context.organization_id),
            "actor_id": context.actor_id,
            "page_size": page_size,
            "mode": "identity_reviews",
        }
    )
    offset = _review_cursor_offset(
        cursor,
        scope_hash=scope_hash,
        set_hash=set_hash,
        count=len(receipts),
    )
    selected = receipts[offset : offset + page_size]
    rows = [
        row
        for receipt in selected
        if (row := _identity_review_row(context.organization_id, receipt)) is not None
    ]
    next_offset = offset + len(selected)
    has_more = next_offset < len(receipts)
    return {
        "reviews": rows,
        "pagination": {
            "count": len(receipts),
            "returned_count": len(rows),
            "page_size": page_size,
            "has_more": has_more,
            "next_cursor": (
                _review_next_cursor(
                    offset=next_offset,
                    scope_hash=scope_hash,
                    set_hash=set_hash,
                )
                if has_more
                else ""
            ),
        },
    }


def _identity_review_detail(
    organization_id,
    review_id: uuid.UUID,
) -> dict[str, Any] | None:
    receipt = KnowledgeAccessReceipt.all_objects.filter(
        organization_id=organization_id,
        id=review_id,
        operation__in=("resolve_identity", "merge_identity"),
        status=KnowledgeAccessReceipt.Status.SUCCEEDED,
    ).first()
    if (
        receipt is None
        or not isinstance(receipt.result_payload, Mapping)
        or (receipt.result_hash and receipt.result_hash != _sha256(receipt.result_payload))
    ):
        return None
    review = _identity_review_row(organization_id, receipt)
    if review is None:
        return None

    merge_receipt = None
    terminal = None
    if receipt.operation == "resolve_identity":
        merge_receipt = (
            KnowledgeAccessReceipt.all_objects.filter(
                organization_id=organization_id,
                operation="merge_identity",
                status=KnowledgeAccessReceipt.Status.SUCCEEDED,
                metadata__review_receipt_id=str(receipt.id),
            )
            .order_by("-created_at", "-id")
            .first()
        )
        if merge_receipt is not None:
            terminal = merge_receipt
    else:
        merge_receipt = receipt

    if merge_receipt is not None:
        split_receipt = (
            KnowledgeAccessReceipt.all_objects.filter(
                organization_id=organization_id,
                operation="split_identity",
                status=KnowledgeAccessReceipt.Status.SUCCEEDED,
                metadata__review_receipt_id=str(merge_receipt.id),
            )
            .order_by("-created_at", "-id")
            .first()
        )
        if split_receipt is not None:
            terminal = split_receipt

    if terminal is None:
        return review
    terminal_payload = terminal.result_payload
    if not isinstance(terminal_payload, Mapping) or (
        terminal.result_hash and terminal.result_hash != _sha256(terminal_payload)
    ):
        return None
    terminal_status = str(terminal_payload.get("disposition") or "")
    if terminal_status not in {"merged", "split"}:
        return None
    review["status"] = terminal_status
    review["allowed_actions"] = []
    review["lineage"] = [
        {
            key: item[key]
            for key in (
                "identity_revision_id",
                "event_type",
                "effective_at",
                "reversible",
                "reversal_of_identity_revision_id",
            )
            if key in item
        }
        for item in terminal_payload.get("lineage", [])
        if isinstance(item, Mapping)
    ]
    review["decision"] = {
        "reason": str(terminal.metadata.get("review_reason") or ""),
        "identity_revision_id": str(terminal_payload.get("identity_revision_id") or ""),
        "receipt": {
            "receipt_id": str(terminal.id),
            "request_id": terminal.request_id,
            "created_at": terminal.created_at.isoformat(),
        },
    }
    return review


_SOURCE_LABELS = {
    "aria_action_outcome_evidence": ("Aria action outcomes", "Governed action outcomes"),
    "crm_record_evidence": ("CRM records", "Accounts, contacts, and engagements"),
    "integration_outcome_evidence": ("Integration outcomes", "Data movement outcomes"),
    "interaction_record_evidence": ("Interaction records", "Conversation transcripts"),
    "research_outcome_evidence": ("Research outcomes", "Research run outcomes"),
    "research_record_evidence": ("Research records", "Company and contact research"),
}


_OUTCOME_CLAIM_PROVIDER = {
    "integration_terminal_outcome": "integration_outcome_evidence",
    "research_stage_outcome": "research_outcome_evidence",
}


def _source_owner_action(provider_key: str) -> dict[str, str] | None:
    if provider_key in {"research_record_evidence", "research_outcome_evidence"}:
        return {
            "route_id": "research",
            "href": "/research/tables",
            "label": "Open Research",
        }
    if provider_key in {"crm_record_evidence", "integration_outcome_evidence"}:
        return {
            "route_id": "integrations",
            "href": "/command-center/integrations",
            "label": "Open Integrations",
        }
    return None


def _source_rows(
    context: KnowledgeRequestContext,
    *,
    include_operational_health: bool,
) -> list[dict[str, Any]]:
    organization_id = context.organization_id
    now = timezone.now()
    stats: dict[str, dict[str, Any]] = {
        key: {
            "object_count": 0,
            "claim_count": 0,
            "evidence_count": 0,
            "review_backlog_count": 0,
            "last_success": None,
        }
        for key in knowledge_registry.providers
    }
    current_ids = set(
        _workspace_projection_queryset(context, query="").values_list(
            "current_revision_id", flat=True
        )
    )
    # Operational outcomes (Ruling 3) are excluded from the workspace
    # population but stay evidence: their provider rows count them here and
    # carry a bounded aggregate, never per-event rows. Materializing the two
    # revision-id sets once avoids both an OR across two IN-subqueries and a
    # duplicate operational_outcome_revisions scan on large tenants.
    outcome_revision_ids = set(
        operational_outcome_revisions(context).values_list("id", flat=True)
    )
    outcome_aggregate = (
        operational_outcome_aggregate(
            context,
            revisions=scoped(AcceptedKnowledgeRevision, context).filter(
                id__in=outcome_revision_ids
            ),
        )
        if outcome_revision_ids
        else []
    )
    all_revision_ids = current_ids.union(outcome_revision_ids)
    population = scoped(AcceptedKnowledgeRevision, context).filter(
        id__in=all_revision_ids
    )
    source_revision_ids = list(
        population.exclude(candidate__source_revision_id__isnull=True)
        .values_list("candidate__source_revision_id", flat=True)
        .distinct()
    )
    # Evidence is counted from its own table, once per source revision, instead
    # of being LEFT JOINed into the claim/object aggregate: the join multiplied
    # every accepted row by its evidence rows and then de-duplicated the product
    # with three COUNT(DISTINCT)s. Same numbers, one bounded statement each.
    evidence_count_by_provider = (
        {
            row["revision__knowledge_object__provider_key"]: int(
                row["evidence_count"] or 0
            )
            for row in scoped(KnowledgeEvidence, context)
            .filter(revision_id__in=source_revision_ids)
            .values("revision__knowledge_object__provider_key")
            .annotate(evidence_count=Count("id", distinct=True))
        }
        if source_revision_ids
        else {}
    )
    accepted_stats = population.values(
        "candidate__source_revision__knowledge_object__provider_key"
    ).annotate(
        object_count=Count(
            "candidate__source_revision__knowledge_object_id",
            distinct=True,
        ),
        claim_count=Count("id", distinct=True),
        last_success=Max("created_at"),
    )
    for accepted in accepted_stats:
        key = accepted["candidate__source_revision__knowledge_object__provider_key"]
        row = stats.setdefault(
            key,
            {
                "object_count": 0,
                "claim_count": 0,
                "evidence_count": 0,
                "review_backlog_count": 0,
                "last_success": None,
            },
        )
        row.update(
            object_count=int(accepted["object_count"] or 0),
            claim_count=int(accepted["claim_count"] or 0),
            evidence_count=evidence_count_by_provider.get(key, 0),
            last_success=accepted["last_success"],
        )
    pending_stats = (
        _pending_candidate_queryset(context)
        .values("source_revision__knowledge_object__provider_key")
        .annotate(review_backlog_count=Count("id"))
    )
    for pending in pending_stats:
        key = pending["source_revision__knowledge_object__provider_key"]
        stats.setdefault(
            key,
            {
                "object_count": 0,
                "claim_count": 0,
                "evidence_count": 0,
                "review_backlog_count": 0,
                "last_success": None,
            },
        )["review_backlog_count"] = int(pending["review_backlog_count"] or 0)
    rows: list[dict[str, Any]] = []
    for key in sorted(stats):
        row = stats[key]
        contract = knowledge_registry.providers.get(key)
        last_success = row["last_success"]
        freshness_seconds = int(getattr(contract, "freshness_seconds", 0) or 0)
        if row["review_backlog_count"]:
            source_status = "review"
        elif (
            last_success
            and freshness_seconds
            and last_success < now - timedelta(seconds=freshness_seconds)
        ):
            source_status = "stale"
        elif last_success:
            source_status = "active"
        else:
            source_status = "ready"
        label, kind_label = _SOURCE_LABELS.get(
            key,
            (key.replace("_", " ").title(), "Evidence source"),
        )
        operational_health = None
        if include_operational_health:
            provider_health = knowledge_registry.read_provider_health(key, str(organization_id))
            health_backlog = int(provider_health.get("backlog_count") or 0)
            latest_attempt = provider_health.get("latest_attempt")
            last_failure = provider_health.get("last_failure")
            latest_status = (
                str(latest_attempt.get("status") or "")
                if isinstance(latest_attempt, Mapping)
                else ""
            )
            if last_failure is not None or latest_status == "failed":
                health_status = "attention"
            elif health_backlog or latest_status in {"queued", "running", "retrying"}:
                health_status = "backlog"
            else:
                health_status = "healthy"
            operational_health = {
                "scope": "organization_provider",
                "status": health_status,
                "backlog_count": health_backlog,
                "last_failure": (
                    last_failure.isoformat() if hasattr(last_failure, "isoformat") else last_failure
                ),
                "latest_attempt": (
                    dict(latest_attempt) if isinstance(latest_attempt, Mapping) else None
                ),
                "recovery": (
                    dict(provider_health["recovery"])
                    if isinstance(provider_health.get("recovery"), Mapping)
                    else None
                ),
            }
        rows.append(
            {
                "key": key,
                "label": label,
                "kind": ", ".join(getattr(contract, "object_types", ())) or "Evidence source",
                "kind_label": kind_label,
                "scope": "authorized",
                "object_count": row["object_count"],
                "claim_count": row["claim_count"],
                "evidence_count": row["evidence_count"],
                "review_backlog_count": row["review_backlog_count"],
                "backlog_count": row["review_backlog_count"],
                "last_success": last_success.isoformat() if last_success else None,
                "last_seen": last_success.isoformat() if last_success else None,
                "status": source_status,
                "owner_action": _source_owner_action(key),
                "operational_health": operational_health,
                "outcome_aggregate": [
                    {k: v for k, v in group.items() if k != "claim_type"}
                    for group in outcome_aggregate
                    if _OUTCOME_CLAIM_PROVIDER.get(group["claim_type"]) == key
                ],
            }
        )
    return rows


def _served_claim_use_rows(
    context: KnowledgeRequestContext,
    *,
    claim_ids: Sequence[str] | None = None,
    created_at__gte=None,
    created_at__lt=None,
):
    """(claim ids, receipt time) for every matching receipt, payload never read twice.

    ``served_claim_ids`` is written from the receipt payload at insert
    (``models.served_claim_ids_for``) and backfilled once by migration 0032, so a
    populated row costs no payload read at all: the overlap predicate is served by
    the column's GIN index, and the rows returned are the receipts that mention
    ``claim_ids`` -- never the organization's receipts as a whole.

    A NULL column means the row was written before that column existed and the
    backfill has not reached it yet -- in a rolling deploy, a receipt an old task
    wrote. Those rows are parsed here with the same single rule the writer uses, so
    the read is exact at every moment rather than only after the backfill; the set
    is bounded by one partial index and shrinks to the handful of rollout rows.
    ``claim_ids=None`` drops the overlap predicate for the one caller that needs
    the organization's day rather than one page's claims.
    """

    base = scoped(KnowledgeAccessReceipt, context).filter(
        status__in=(
            KnowledgeAccessReceipt.Status.SUCCEEDED,
            KnowledgeAccessReceipt.Status.TRUNCATED,
        ),
        operation__in=("resolve", "operational_context"),
    ).exclude(
        operation="operational_context",
        metadata__consumer_surface="organization_knowledge_workspace",
    )
    if created_at__gte is not None:
        base = base.filter(created_at__gte=created_at__gte, created_at__lt=created_at__lt)

    populated = base.filter(served_claim_ids__isnull=False)
    if claim_ids is not None:
        populated = populated.filter(served_claim_ids__overlap=list(claim_ids))
    # ``order_by()`` clears the model's default ``-created_at, id``: the caller
    # aggregates per claim and never depends on order, and the sort turned 24,000
    # matched rows into a 5 MB external merge on disk (987 ms measured).
    rows = list(populated.order_by().values_list("served_claim_ids", "created_at"))
    for operation, payload, created_at in base.filter(
        served_claim_ids__isnull=True
    ).order_by().values_list("operation", "result_payload", "created_at"):
        rows.append((served_claim_ids_for(operation, payload), created_at))
    return rows


def _served_claim_use_counts(
    context: KnowledgeRequestContext,
    *,
    claim_ids: Sequence[str] | None = None,
    created_at__gte=None,
    created_at__lt=None,
) -> dict[str, dict[str, Any]]:
    """Aggregate ``(count, last_used_at)`` per served claim id in PostgreSQL.

    Commonly served claims on large-receipt tenants match tens of thousands of
    ``KnowledgeAccessReceipt`` rows even with ``ok_receipt_served_claims_gin``.
    Aggregating via ``CROSS JOIN LATERAL unnest(r.served_claim_ids)`` inside
    PostgreSQL returns at most ``len(claim_ids)`` rows instead of streaming
    every matched ``text[]`` array into Python, while preserving exact
    duplicate-id counting, ``MAX(created_at)``, tenant DB routing, and the
    rolling-deploy ``served_claim_ids IS NULL`` fallback.
    """

    if claim_ids is not None and not claim_ids:
        return {}

    wanted_ids = list(claim_ids) if claim_ids is not None else None
    wanted_set = set(wanted_ids) if wanted_ids is not None else None
    base = scoped(KnowledgeAccessReceipt, context).filter(
        status__in=(
            KnowledgeAccessReceipt.Status.SUCCEEDED,
            KnowledgeAccessReceipt.Status.TRUNCATED,
        ),
        operation__in=("resolve", "operational_context"),
    ).exclude(
        operation="operational_context",
        metadata__consumer_surface="organization_knowledge_workspace",
    )
    if created_at__gte is not None:
        base = base.filter(created_at__gte=created_at__gte, created_at__lt=created_at__lt)

    uses: dict[str, dict[str, Any]] = {}

    def record_use(claim_id: str, count: int, last_used_at) -> None:
        if wanted_set is not None and claim_id not in wanted_set:
            return
        row = uses.get(claim_id)
        if row is None:
            uses[claim_id] = {"count": count, "last_used_at": last_used_at}
            return
        row["count"] += count
        if last_used_at is not None and (
            row["last_used_at"] is None or last_used_at > row["last_used_at"]
        ):
            row["last_used_at"] = last_used_at

    populated = base.filter(served_claim_ids__isnull=False)
    if wanted_ids is not None:
        populated = populated.filter(served_claim_ids__overlap=wanted_ids)

    using = populated.db
    db_conn = connections[using]
    if db_conn.vendor == "postgresql":
        inner_qs = populated.order_by().values("served_claim_ids", "created_at")
        inner_sql, inner_params = inner_qs.query.get_compiler(using=using).as_sql()
        params: list[Any] = list(inner_params)
        claim_filter = ""
        if wanted_ids is not None:
            claim_filter = "WHERE u.claim_id = ANY(%s) "
            params.append(wanted_ids)
        sql = (
            "SELECT u.claim_id, COUNT(*), MAX(r.created_at) "
            f"FROM ({inner_sql}) AS r "
            "CROSS JOIN LATERAL unnest(r.served_claim_ids) AS u(claim_id) "
            f"{claim_filter}"
            "GROUP BY u.claim_id"
        )
        with db_conn.cursor() as cursor:
            cursor.execute(sql, params)
            for claim_id, count, last_used_at in cursor.fetchall():
                record_use(str(claim_id), int(count), last_used_at)
    else:
        for served_ids, created_at in populated.order_by().values_list(
            "served_claim_ids", "created_at"
        ):
            for claim_id in served_ids or ():
                record_use(str(claim_id), 1, created_at)

    for operation, payload, created_at in base.filter(
        served_claim_ids__isnull=True
    ).order_by().values_list("operation", "result_payload", "created_at"):
        for claim_id in served_claim_ids_for(operation, payload):
            record_use(str(claim_id), 1, created_at)

    return uses


def _authorized_claim_usage(
    context: KnowledgeRequestContext,
    *,
    now,
    projection_ids: Sequence[str],
) -> tuple[dict[str, dict[str, Any]], int]:
    """Served counts for the projections on this page, and the organization's day.

    ``usage`` answers, per projection the caller is about to show, how often its
    claims were served and when they were last served: every revision of those
    projections that a receipt mentions, re-authorized with the same predicate the
    page itself uses, then summed per projection.

    ``used_today`` is the WHOLE ORGANIZATION's count of authorized claim uses
    today -- the number the summary reports -- so it is read from today's
    receipts, never scoped to this page.

    Six statements at most: the page's authorized revisions, the receipts that
    mention them (populated rows, then any NULL rows), today's receipts, and
    today's revisions for the authorization check. ``result_payload`` is read only
    for the rows whose derived ids were never written (the rolling-deploy window,
    served by its own partial index), so once the backfill has run the cost is
    bounded by the receipts that mention this page's claims and by one local day
    of receipts -- never by how many receipts the organization has written.
    """

    wanted = [str(value) for value in projection_ids if str(value or "")]
    today = timezone.localdate(now)
    zone = timezone.get_current_timezone()
    day_start = timezone.make_aware(datetime.combine(today, time.min), zone)
    day_end = timezone.make_aware(datetime.combine(today + timedelta(days=1), time.min), zone)

    with _bound_tenant_read(context.organization_id):
        authorized_projection_of: dict[str, str] = {}
        if wanted:
            page_revisions = list(
                scoped(AcceptedKnowledgeRevision, context)
                .filter(
                    projection_id__in=wanted,
                    projection__status=AcceptedKnowledgeProjection.Status.ACTIVE,
                )
                .select_related("projection", "access_policy", "candidate")
            )
            for revision in page_revisions:
                if _accepted_revision_is_authorized(context, revision):
                    authorized_projection_of[str(revision.id)] = str(revision.projection_id)

        usage: dict[str, dict[str, Any]] = {}
        if authorized_projection_of:
            page_uses = _served_claim_use_counts(
                context, claim_ids=list(authorized_projection_of)
            )
            for claim_id, projection_id in authorized_projection_of.items():
                claim_uses = page_uses.get(claim_id)
                if claim_uses is None:
                    continue
                row = usage.setdefault(projection_id, {"count": 0, "last_used_at": None})
                row["count"] += claim_uses["count"]
                last_used_at = claim_uses["last_used_at"]
                if row["last_used_at"] is None or last_used_at > row["last_used_at"]:
                    row["last_used_at"] = last_used_at

        today_uses = _served_claim_use_counts(
            context,
            created_at__gte=day_start,
            created_at__lt=day_end,
        )
        used_today = 0
        if today_uses:
            today_revisions = (
                scoped(AcceptedKnowledgeRevision, context)
                .filter(
                    id__in=list(today_uses),
                    projection__status=AcceptedKnowledgeProjection.Status.ACTIVE,
                )
                .select_related("projection", "access_policy", "candidate")
            )
            for revision in today_revisions:
                if not _accepted_revision_is_authorized(context, revision):
                    continue
                used_today += today_uses[str(revision.id)]["count"]

    for row in usage.values():
        if row["last_used_at"] is not None:
            row["last_used_at"] = row["last_used_at"].isoformat()
    return usage, used_today


def _claim_history(
    context: KnowledgeRequestContext,
    projection_ids: list[str],
) -> dict[str, list[dict[str, Any]]]:
    organization_id = context.organization_id
    histories: dict[str, list[dict[str, Any]]] = {}
    retracted = set(
        AcceptedKnowledgeRetraction.all_objects.filter(
            organization_id=organization_id,
            projection_id__in=projection_ids,
        ).values_list("revision_id", flat=True)
    )
    invalidated = set(
        AcceptedKnowledgeInvalidation.all_objects.filter(
            organization_id=organization_id,
            revision__projection_id__in=projection_ids,
        ).values_list("revision_id", flat=True)
    )
    revisions = (
        AcceptedKnowledgeRevision.all_objects.filter(
            organization_id=organization_id,
            projection_id__in=projection_ids,
        )
        .select_related("projection", "access_policy", "candidate")
        .order_by("projection_id", "-revision_number")
    )
    for revision in revisions:
        if not _accepted_revision_is_authorized(context, revision):
            continue
        if revision.id in invalidated:
            continue
        status_value = (
            "retracted"
            if revision.id in retracted
            else (
                "current"
                if revision.projection.current_revision_id == revision.id
                else "superseded"
            )
        )
        histories.setdefault(str(revision.projection_id), []).append(
            {
                "revision_id": str(revision.id),
                "revision_number": revision.revision_number,
                "status": status_value,
                "text": _accepted_claim_text(
                    revision.payload, claim_type=revision.claim_type
                ),
                "as_of": revision.as_of.isoformat(),
                "valid_until": (revision.valid_until.isoformat() if revision.valid_until else None),
                "created_at": revision.created_at.isoformat(),
            }
        )
    return histories


def _inactive_evolution(context: KnowledgeRequestContext) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    projections = list(
        scoped(AcceptedKnowledgeProjection, context).filter(
            required_access_grants=[]
        )
        .exclude(status=AcceptedKnowledgeProjection.Status.ACTIVE)
        .order_by("-updated_at")[:100]
    )
    # One statement for the up-to-100 current revisions: the per-row fetch was
    # up to 100 statements on a read that is already on the workspace path.
    revisions = {
        revision.id: revision
        for revision in scoped(AcceptedKnowledgeRevision, context).filter(
            id__in=[
                projection.current_revision_id
                for projection in projections
                if projection.current_revision_id
            ]
        ).only("id", "payload", "claim_type", "revision_number")
    }
    for projection in projections:
        revision = revisions.get(projection.current_revision_id)
        events.append(
            {
                "projection_id": str(projection.id),
                "status": projection.status,
                "object_type": projection.object_type,
                "subject_ref": projection.subject_ref,
                "text": _accepted_claim_text(
                    revision.payload, claim_type=revision.claim_type
                )
                if revision
                else "",
                "revision_number": revision.revision_number if revision else None,
                "updated_at": projection.updated_at.isoformat(),
            }
        )
    return events


def _relationship_rows(
    context: KnowledgeRequestContext,
    projection_ids: list[str],
) -> list[dict[str, Any]]:
    if not projection_ids:
        return []
    rows = list(
        _visible_relationship_queryset(context)
        .filter(
            source_projection_id__in=projection_ids,
            target_projection_id__in=projection_ids,
        )
        .select_related(
            "source_projection",
            "target_projection",
            "evidence_revision__access_policy",
            "evidence_revision__projection",
        )[:200]
    )
    endpoint_revision_ids = {
        revision_id
        for row in rows
        for revision_id in (
            row.source_projection.current_revision_id,
            row.target_projection.current_revision_id,
        )
        if revision_id
    }
    endpoint_revisions = {
        revision.id: revision
        for revision in AcceptedKnowledgeRevision.all_objects.filter(
            organization_id=context.organization_id,
            id__in=endpoint_revision_ids,
        )
    }
    result: list[dict[str, Any]] = []
    for row in rows:
        source_revision = endpoint_revisions.get(row.source_projection.current_revision_id)
        target_revision = endpoint_revisions.get(row.target_projection.current_revision_id)
        if source_revision is None or target_revision is None:
            continue
        result.append(
            {
                "id": str(row.id),
                "source_projection_id": str(row.source_projection_id),
                "target_projection_id": str(row.target_projection_id),
                "relationship_type": row.relationship_type,
                "evidence_revision_id": (
                    str(row.evidence_revision_id) if row.evidence_revision_id else None
                ),
                "source": {
                    "claim_id": str(source_revision.id),
                    "object_type": row.source_projection.object_type,
                    "subject_ref": row.source_projection.subject_ref,
                    "text": _accepted_claim_text(
                        source_revision.payload, claim_type=source_revision.claim_type
                    ),
                },
                "target": {
                    "claim_id": str(target_revision.id),
                    "object_type": row.target_projection.object_type,
                    "subject_ref": row.target_projection.subject_ref,
                },
            }
        )
    return result


def _profile_payload(profile) -> dict[str, Any]:
    return {
        "id": profile.id,
        "slug": profile.slug,
        "name": profile.name,
        "revision": profile.revision,
    }


def _page_size(value: Any, *, default: int) -> int:
    if value in (None, ""):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise KnowledgeServiceError("page_size must be between 1 and 100") from exc
    if not 1 <= parsed <= 100:
        raise KnowledgeServiceError("page_size must be between 1 and 100")
    return parsed


def _workspace_sections(request) -> frozenset[str]:
    """The payload sections this request asked for.

    ``sections`` is additive and optional: absent (or ``all``) is every section and
    the response every client already parses; any other value names a tab intent.
    An unknown value is a 400 with one fixed detail rather than a silent fallback,
    because a typo that quietly returns everything is a performance bug nobody sees.
    """

    raw = str(request.query_params.get("sections") or "").strip().lower()
    if not raw:
        return WORKSPACE_SECTIONS["all"]
    sections = WORKSPACE_SECTIONS.get(raw)
    if sections is None:
        raise KnowledgeServiceError(
            f"sections must be one of {_WORKSPACE_SECTION_VALUES}"
        )
    return sections


def _enrich_claims(
    context: KnowledgeRequestContext,
    claims: list[dict[str, Any]],
    *,
    usage: Mapping[str, Mapping[str, Any]],
) -> None:
    histories = _claim_history(
        context,
        [str(row["projection_id"]) for row in claims],
    )
    for claim in claims:
        projection_id = str(claim["projection_id"])
        claim["usage"] = dict(usage.get(projection_id, {"count": 0, "last_used_at": None}))
        claim["history"] = histories.get(projection_id, [])


class KnowledgeAccessGrantView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def get(self, request):
        organization = _organization(request)
        if (
            organization is None
            or resolve_active_membership_admin_authority(
                organization=organization,
                actor=request.user,
            )
            is None
        ):
            return Response(
                {"detail": "Active organization administrator membership is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        search = str(request.query_params.get("search") or "").strip()[:255]
        raw_page_size = request.query_params.get("page_size")
        try:
            page_size = 25 if raw_page_size in (None, "") else int(raw_page_size)
        except (TypeError, ValueError):
            page_size = 0
        if isinstance(raw_page_size, bool) or not 1 <= page_size <= 50:
            return Response(
                {"detail": "page_size must be between 1 and 50"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            context = _request_context(request, operation="access-grant-list")
            after_member_id = _access_grant_cursor(
                str(request.query_params.get("cursor") or "").strip(),
                organization_id=organization.id,
                search=search,
            )
            member_page = list_active_membership_summaries(
                organization=organization,
                search=search,
                after_membership_id=after_member_id,
                limit=page_size + 1,
            )
            has_more = len(member_page) > page_size
            members = member_page[:page_size]
            selected = None
            selected_assignments = []
            selected_id = str(request.query_params.get("member_id") or "").strip()
            if selected_id:
                selected_summary = find_active_membership_summary(
                    organization=organization,
                    membership_id=selected_id,
                )
                if selected_summary is None:
                    raise KnowledgeNotFound("active organization member not found")
                selected_assignments = member_grant_assignments(
                    context,
                    membership_id=selected_summary.membership_id,
                )
                selected = {
                    **_member_summary(selected_summary),
                    "assignments": selected_assignments,
                }
            return Response(
                {
                    "schema_version": "knowledge-access-grants.v1",
                    "members": [_member_summary(row) for row in members],
                    "selected_member": selected,
                    "grant_catalog": access_grant_catalog(
                        context,
                        assigned_grants=selected_assignments,
                    ),
                    "pagination": {
                        "next_cursor": (
                            _access_grant_next_cursor(
                                organization_id=organization.id,
                                search=search,
                                after_member_id=members[-1].membership_id,
                            )
                            if has_more and members
                            else ""
                        )
                    },
                }
            )
        except KnowledgeNotFound as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except KnowledgeServiceError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class KnowledgeAccessGrantDecisionView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request):
        organization = _organization(request)
        if (
            organization is None
            or resolve_active_membership_admin_authority(
                organization=organization,
                actor=request.user,
            )
            is None
        ):
            return Response(
                {"detail": "Active organization administrator membership is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        expected_fields = {
            "decision",
            "member_id",
            "grant_key",
            "expected_version",
            "reason",
            "idempotency_key",
        }
        if not isinstance(request.data, Mapping) or set(request.data) != expected_fields:
            return Response(
                {
                    "detail": "decision, member, grant, version, reason, and idempotency are required."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        member = find_active_membership_summary(
            organization=organization,
            membership_id=request.data.get("member_id"),
        )
        if member is None:
            return Response(
                {"detail": "active organization member not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        try:
            idempotency_key = str(uuid.UUID(str(request.data.get("idempotency_key"))))
        except (TypeError, ValueError):
            return Response(
                {"detail": "idempotency_key must be a UUID"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        context = _request_context(
            request,
            operation="access-grant-decision",
            write=True,
            request_id=f"knowledge-access-grant:{idempotency_key}",
        )
        try:
            result = decide_access_grant(
                context,
                membership_id=member.membership_id,
                grant_key=request.data.get("grant_key"),
                decision=request.data.get("decision"),
                expected_version=request.data.get("expected_version"),
                reason=request.data.get("reason"),
            )
            return Response(result)
        except KnowledgeGrantAssignmentStale as exc:
            return Response(
                {
                    "code": "stale_assignment",
                    "detail": str(exc),
                    "expected_version": exc.expected_version,
                    "current_version": exc.current_version,
                    "current_status": exc.current_status,
                },
                status=status.HTTP_409_CONFLICT,
            )
        except KnowledgeIdempotencyConflict as exc:
            return Response(
                {"code": "idempotency_conflict", "detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        except KnowledgeNotFound as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except KnowledgeServiceError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class KnowledgeWorkspaceView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def post(self, request):
        organization = _organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        operation = str(request.data.get("operation") or "").strip()
        try:
            if operation == "preview_context_profile":
                profile = resolve_context_profile_lens(
                    organization,
                    str(request.data.get("profile") or "").strip(),
                )
                if profile is None:
                    raise KnowledgeNotFound("context profile not found")
                selection_lens = request.data.get("selection_lens")
                if selection_lens is None:
                    selection_lens = profile.selection_lens
                if not isinstance(selection_lens, dict):
                    raise KnowledgeServiceError("selection_lens must be an object")
                page = browse_accepted_page(
                    _request_context(request, operation="draft-profile-preview"),
                    page_size=100,
                    selection_lens=selection_lens,
                    profile_binding={
                        **_profile_payload(profile),
                        "mode": "draft_preview",
                    },
                )
                selection = dict(page["selection"])
                selection["included_claim_ids_truncated"] = page["pagination"]["has_more"]
                selection["excluded_truncated"] = selection["excluded_count"] > len(
                    selection["excluded"]
                )
                return Response(selection)

            if operation == "compare_context_profiles":
                left = resolve_context_profile_lens(
                    organization,
                    str(request.data.get("left_profile") or "").strip(),
                )
                right = resolve_context_profile_lens(
                    organization,
                    str(request.data.get("right_profile") or "").strip(),
                )
                if left is None or right is None:
                    raise KnowledgeNotFound("context profile not found")
                if left.id == right.id:
                    raise KnowledgeServiceError("choose two different context profiles")
                context = _request_context(request, operation="compare-context-profiles")
                result = compare_accepted_profiles(
                    context,
                    left_lens=left.selection_lens,
                    right_lens=right.selection_lens,
                    left_profile=_profile_payload(left),
                    right_profile=_profile_payload(right),
                    partition=str(request.data.get("partition") or "").strip(),
                    page_size=_page_size(request.data.get("page_size"), default=72),
                    cursor=str(request.data.get("cursor") or "").strip(),
                )
                usage, _used_today = _authorized_claim_usage(
                    context,
                    now=timezone.now(),
                    projection_ids=[
                        str(row["projection_id"]) for row in result["claims"]
                    ],
                )
                _enrich_claims(context, result["claims"], usage=usage)
                return Response(result)

            return Response(
                {"detail": "Unsupported knowledge operation."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except KnowledgeCursorStale as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        except KnowledgeNotFound as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except KnowledgeServiceError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    def get(self, request):
        organization = _organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        search = str(request.query_params.get("search") or "").strip()
        profile_ref = str(request.query_params.get("profile") or "").strip()
        try:
            # Parsed before any read: an unknown value is the documented 400 even when
            # the cursor is stale or the profile is missing, and a typo costs no page.
            sections = _workspace_sections(request)
            selected_profile = None
            selection_lens = None
            profile_binding: dict[str, Any] = {}
            if profile_ref:
                profile = resolve_context_profile_lens(organization, profile_ref)
                if profile is None:
                    raise KnowledgeNotFound("context profile not found")
                selected_profile = _profile_payload(profile)
                selection_lens = profile.selection_lens
                profile_binding = selected_profile
            context = _request_context(request, operation="browse")
            page = browse_accepted_page(
                context,
                query=search,
                page_size=_page_size(
                    request.query_params.get("page_size"),
                    default=100,
                ),
                cursor=str(request.query_params.get("cursor") or "").strip(),
                selection_lens=selection_lens,
                profile_binding=profile_binding,
            )
            claims = page["claims"]
            can_manage = IsOrganizationAdmin().has_permission(request, self)
            # Every payload-reading tab needs the page's selection and pagination, so
            # the page request always runs; everything else is computed only when the
            # requested tab renders it, and a skipped section is omitted from the
            # response rather than serialized as an empty list or a zero.
            payload: dict[str, Any] = {}
            if "summary" in sections:
                now = timezone.now()
                usage, used_today = _authorized_claim_usage(
                    context,
                    now=now,
                    projection_ids=[str(row["projection_id"]) for row in claims],
                )
                summary = accepted_workspace_summary(context, now=now)
                summary["pending_review_count"] = (
                    _pending_candidate_queryset(context).count() if can_manage else 0
                )
                summary["used_today"] = used_today
                payload["summary"] = summary
            if "claims" in sections:
                if "summary" not in sections:
                    now = timezone.now()
                    usage, _used_today = _authorized_claim_usage(
                        context,
                        now=now,
                        projection_ids=[str(row["projection_id"]) for row in claims],
                    )
                _enrich_claims(context, claims, usage=usage)
                payload["claims"] = claims
            if "candidates" in sections:
                payload["candidates"] = (
                    _candidate_rows(context, can_decide=True) if can_manage else []
                )
            if "sources" in sections:
                payload["sources"] = _source_rows(
                    context,
                    include_operational_health=can_manage,
                )
            if "relationships" in sections:
                payload["relationships"] = _relationship_rows(
                    context, [str(row["projection_id"]) for row in claims]
                )
            if "evolution" in sections:
                payload["evolution"] = _inactive_evolution(context)
            payload["selection"] = page["selection"]
            payload["pagination"] = page["pagination"]
            payload["selected_profile"] = selected_profile
            payload["can_manage"] = can_manage
            return Response(payload)
        except KnowledgeCursorStale as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        except KnowledgeNotFound as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except KnowledgeServiceError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class KnowledgeClaimDetailView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request, claim_id):
        if _organization(request) is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            context = _request_context(request, operation="claim-detail")
            result = accepted_claim_detail(
                context,
                claim_id=claim_id,
            )
            claim = result.get("claim")
            projection_id = (
                str(claim.get("projection_id") or "") if isinstance(claim, dict) else ""
            )
            usage, _used_today = _authorized_claim_usage(
                context,
                now=timezone.now(),
                projection_ids=[projection_id] if projection_id else [],
            )
            if isinstance(claim, dict):
                claim["usage"] = dict(
                    usage.get(projection_id, {"count": 0, "last_used_at": None})
                )
            return Response(result)
        except KnowledgeNotFound as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except KnowledgeServiceError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class KnowledgeSourceRecoveryView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request, provider_key):
        organization = _organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if set(request.data) != {"idempotency_key"}:
            return Response(
                {"detail": "idempotency_key is the only accepted field."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        raw_key = request.data.get("idempotency_key")
        try:
            idempotency_key = str(uuid.UUID(str(raw_key)))
        except (TypeError, ValueError):
            return Response(
                {"detail": "idempotency_key must be a UUID."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            result = knowledge_registry.recover_provider(
                provider_key,
                organization=organization,
                actor_id=str(request.user.pk),
                idempotency_key=idempotency_key,
            )
            return Response(result, status=status.HTTP_202_ACCEPTED)
        except KnowledgeRecoveryUnavailable as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except KnowledgeRegistryError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except RequestHashCollisionError as exc:
            return Response(
                {"code": "idempotency_mismatch", "detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        except PendingCapacityExceeded as exc:
            response = Response(
                {
                    "code": "recovery_capacity",
                    "detail": "Recovery is temporarily at capacity.",
                    "retry_after": exc.retry_after,
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
            response["Retry-After"] = str(exc.retry_after)
            return response


class KnowledgeCandidateListView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request):
        if _organization(request) is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            can_decide = IsOrganizationAdmin().has_permission(request, self)
            return Response(
                _candidate_page(
                    _request_context(request, operation="candidate-list"),
                    search=str(request.query_params.get("search") or "").strip(),
                    page_size=_page_size(request.query_params.get("page_size"), default=100),
                    cursor=str(request.query_params.get("cursor") or "").strip(),
                    can_decide=can_decide,
                    reflection_only=request.query_params.get("kind") == "reflection",
                )
            )
        except KnowledgeCursorStale as exc:
            return Response(
                {"code": "stale_review_set", "detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        except KnowledgeServiceError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class KnowledgeCandidateDetailView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request, candidate_id):
        organization = _organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        context = _request_context(request, operation="candidate-detail")
        candidate = (
            _pending_candidate_queryset(context)
            .select_related("source_revision", "source_revision__knowledge_object")
            .filter(id=candidate_id)
            .first()
        )
        if candidate is None:
            return Response({"detail": "candidate not found"}, status=status.HTTP_404_NOT_FOUND)
        row = _candidate_rows(
            context,
            [candidate],
            can_decide=IsOrganizationAdmin().has_permission(request, self),
        )[0]
        row.update(
            {
                "payload": dict(candidate.payload or {}),
                "anchor_refs": list(candidate.anchor_refs or []),
                "derivation": dict(candidate.derivation or {}),
                "candidate_hash": candidate.candidate_hash,
                "evidence_hash": candidate.evidence_hash,
            }
        )
        return Response({"candidate": row})


class KnowledgeConflictListView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request):
        if _organization(request) is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            result = browse_conflicts_page(
                _request_context(request, operation="conflict-list"),
                page_size=_page_size(request.query_params.get("page_size"), default=100),
                cursor=str(request.query_params.get("cursor") or "").strip(),
            )
            if not IsOrganizationAdmin().has_permission(request, self):
                for conflict in result["conflicts"]:
                    conflict["allowed_actions"] = []
            return Response(result)
        except KnowledgeCursorStale as exc:
            return Response(
                {"code": "stale_review_set", "detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        except KnowledgeServiceError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class KnowledgeClaimReviewView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def get(self, request, claim_id):
        if _organization(request) is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            return Response(
                accepted_claim_review_detail(
                    _request_context(request, operation="claim-review"),
                    claim_id=claim_id,
                )
            )
        except KnowledgeNotFound as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except KnowledgeServiceError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class KnowledgeIdentityReviewListView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def get(self, request):
        if _organization(request) is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            return Response(
                _identity_review_page(
                    _request_context(request, operation="identity-review-list"),
                    page_size=_page_size(request.query_params.get("page_size"), default=100),
                    cursor=str(request.query_params.get("cursor") or "").strip(),
                )
            )
        except KnowledgeCursorStale as exc:
            return Response(
                {"code": "stale_review_set", "detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        except KnowledgeServiceError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class KnowledgeIdentityReviewDetailView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def get(self, request, review_id):
        organization = _organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        review = _identity_review_detail(organization.id, review_id)
        if review is None:
            return Response(
                {"detail": "identity review not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response({"review": review})


class KnowledgeIdentityReviewDecisionView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request, review_id):
        organization = _organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        decision = str(request.data.get("decision") or "").strip().lower()
        if decision not in {"merge", "reverse"}:
            return Response(
                {"detail": "Choose merge or reverse."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        selected_identity_ids = request.data.get("selected_identity_ids")
        selected_evidence_ids = request.data.get("selected_evidence_ids")
        expected_revision_ids = request.data.get("expected_revision_ids")
        reason = str(request.data.get("reason") or "").strip()
        if (
            not isinstance(selected_identity_ids, list)
            or not isinstance(selected_evidence_ids, list)
            or not isinstance(expected_revision_ids, Mapping)
            or not reason
        ):
            return Response(
                {
                    "detail": "Identity choice, evidence, expected revisions, and reason are required."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        context = _request_context(request, operation="identity-review", write=True)
        try:
            result = decide_identity_review(
                context,
                review_receipt_id=review_id,
                selected_identity_ids=selected_identity_ids,
                selected_evidence_ids=selected_evidence_ids,
                expected_revision_ids=dict(expected_revision_ids),
                decision_type="split" if decision == "reverse" else "merge",
                reason=reason,
                actor_id=context.actor_id,
                idempotency_key=f"identity-review:{review_id}",
                reversal_of_identity_revision_id=str(
                    request.data.get("reversal_of_identity_revision_id") or ""
                ).strip(),
            )
            next_review_href = None
            if result["disposition"] == "merged":
                next_review_href = (
                    "/api/v1/organization-knowledge/identity-reviews/"
                    f"{result['receipt']['receipt_id']}/"
                )
            return Response(
                {
                    "status": result["disposition"],
                    "review_id": str(review_id),
                    "review_href": (
                        "/api/v1/organization-knowledge/identity-reviews/" f"{review_id}/"
                    ),
                    **(
                        {"next_review_href": next_review_href}
                        if next_review_href is not None
                        else {}
                    ),
                    "identity_revision_id": result["identity_revision_id"],
                    "receipt": result["receipt"],
                    "lineage": result.get("lineage", []),
                }
            )
        except KnowledgeNotFound as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except KnowledgeIdempotencyConflict as exc:
            return Response(
                {"code": "idempotency_conflict", "detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        except KnowledgeServiceError as exc:
            code = "stale_current" if "stale" in str(exc).lower() else "invalid_identity_review"
            return Response(
                {"code": code, "detail": str(exc)},
                status=(
                    status.HTTP_409_CONFLICT
                    if code == "stale_current"
                    else status.HTTP_400_BAD_REQUEST
                ),
            )


def _owner_handoff(candidate: KnowledgeCandidate) -> dict[str, Any]:
    claim_contract = knowledge_registry.claim_types.get(candidate.claim_type)
    owner_surface = getattr(claim_contract, "owner_surface", "organization_knowledge")
    authority = next(
        (
            row
            for row in knowledge_registry.authorities.values()
            if candidate.claim_type in row.claim_types
            and row.authority_type != "deterministic_policy"
        ),
        None,
    )
    if authority is not None:
        owner_surface = authority.owner_surface
    destinations = {
        "brain_training": ("/research/tables", "Research runs"),
        "quote_to_cash_engine": ("/command-center/quotes", "Quotes"),
        "lanes": ("/command-center/lanes", "Lanes"),
        "outbound_engine": ("/command-center/sequences", "Sequences"),
    }
    href, label = destinations.get(owner_surface, ("/command-center", "Command Center"))
    return {
        "destination": {"kind": "surface", "key": owner_surface},
        "href": href,
        "label": label,
        "action_label": f"Open {label}",
        "capability": "knowledge.accepted-publication.v1",
        "operation": "review_candidate",
    }


def _owner_handoff_response(candidate: KnowledgeCandidate) -> Response:
    handoff = _owner_handoff(candidate)
    return Response(
        {
            "code": "owner_handoff_required",
            "detail": (
                "This decision requires its registered domain owner. "
                "The proposal remains pending."
            ),
            "handoff": handoff,
        },
        status=status.HTTP_409_CONFLICT,
    )


def _stale_current_response(exc: KnowledgeCurrentRevisionConflict) -> Response:
    return Response(
        {
            "code": "stale_current",
            "detail": str(exc),
            "expected_current_revision_id": exc.expected_current_revision_id,
            "current_revision_id": exc.current_revision_id,
        },
        status=status.HTTP_409_CONFLICT,
    )


class KnowledgeCandidateTriageView(APIView):
    """Run Jev triage over a bounded batch of pending candidates.

    Labels and prioritizes only: the queue, its decisions, and admission
    authority are untouched. No-op when the org flag or the judgment service
    is unavailable.
    """

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request):
        organization = _organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            limit = _page_size(request.data.get("limit"), default=25)
        except (TypeError, ValueError):
            return Response({"detail": "limit must be a number"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            return Response(
                triage_candidates(
                    _request_context(request, operation="candidate-triage", write=True),
                    limit=limit,
                )
            )
        except KnowledgeServiceError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class KnowledgeIdentityReviewTriageView(APIView):
    """Run Jev routing over a bounded batch of identity reviews.

    Annotates and orders the review list only: merge/split decisions and their
    authority checks are untouched. No-op when the org flag or the judgment
    service is unavailable.
    """

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request):
        organization = _organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            limit = _page_size(request.data.get("limit"), default=25)
        except (TypeError, ValueError):
            return Response({"detail": "limit must be a number"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            return Response(
                route_identity_reviews(
                    _request_context(request, operation="identity-review-triage", write=True),
                    limit=limit,
                )
            )
        except KnowledgeServiceError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class KnowledgeCandidateDecisionView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request, candidate_id):
        organization = _organization(request)
        decision = str(request.data.get("decision") or "").strip().lower()
        reason = str(request.data.get("reason") or "").strip()
        if decision not in {"accept", "reject"}:
            return Response(
                {"detail": "Choose accept or reject."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        knowledge_alias = current_tenant_db_alias()
        try:
            with transaction.atomic(using=knowledge_alias):
                context = _request_context(request, operation=decision, write=True)
                candidate = (
                    _pending_candidate_queryset(context, live=True)
                    .select_for_update()
                    .select_related("source_revision", "source_revision__knowledge_object")
                    .filter(id=candidate_id)
                    .first()
                )
                if candidate is None:
                    raise KnowledgeNotFound("candidate not found")
                if decision == "reject":
                    if not reason:
                        return Response(
                            {"detail": "Add a short reason for rejecting this claim."},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    result = reject_candidate(
                        context,
                        candidate_id=candidate.id,
                        reason=reason,
                        idempotency_key=f"workspace-reject:{candidate.candidate_hash}",
                    )
                    return Response(result)
                candidate_row = _candidate_rows(context, [candidate])[0]
                if candidate_row["current_claim"] is not None:
                    raise KnowledgeServiceError(
                        "This proposal replaces an active claim; use the correction action."
                    )
                route = (
                    ("reflection_publisher", "reflection_human_review")
                    if candidate.claim_type == "reflection_finding"
                    else _deterministic_acceptance_route(candidate.claim_type)
                )
                if route is None:
                    return _owner_handoff_response(candidate)
                publisher_key, authority_key = route
                result = publish_accepted(
                    context,
                    registry=knowledge_registry,
                    configuration=_registry_configuration(organization.id),
                    candidate_id=candidate.id,
                    publisher_key=publisher_key,
                    authority_key=authority_key,
                    object_type=("reflection" if candidate.claim_type == "reflection_finding"
                                 else candidate.source_revision.knowledge_object.object_type),
                    idempotency_key=f"workspace-accept:{candidate.candidate_hash}",
                    approval_receipt_ref=f"organization-admin:{request.user.id}",
                    decision_reason=reason,
                )
                return Response(result)
        except KnowledgeCurrentRevisionConflict as exc:
            return _stale_current_response(exc)
        except KnowledgeNotFound as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except KnowledgeIdempotencyConflict as exc:
            return Response(
                {"code": "idempotency_conflict", "detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        except KnowledgeServiceError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class KnowledgeClaimDecisionView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request, claim_id):
        organization = _organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        decision = str(request.data.get("decision") or "").strip().lower()
        reason = str(request.data.get("reason") or "").strip()
        expected_id = str(request.data.get("expected_current_revision_id") or "").strip()
        if decision not in {"correct", "retract"}:
            return Response(
                {"detail": "Choose correct or retract."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not reason:
            return Response(
                {"detail": "Add a short reason for this decision."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not expected_id or expected_id != str(claim_id):
            return Response(
                {"detail": "expected_current_revision_id must match the claim being reviewed."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        context = _request_context(request, operation=decision, write=True)
        try:
            if decision == "correct":
                result = correct_accepted(
                    context,
                    organization=organization,
                    actor=request.user,
                    registry=knowledge_registry,
                    configuration=_registry_configuration(organization.id),
                    expected_current_revision_id=expected_id,
                    candidate_id=str(request.data.get("replacement_candidate_id") or "").strip(),
                    reason=reason,
                )
                return Response(
                    {
                        **result,
                        "status": "corrected",
                        "review_href": (
                            "/api/v1/organization-knowledge/claims/"
                            f"{result['accepted_revision_id']}/review/"
                        ),
                    }
                )
            revision = (
                AcceptedKnowledgeRevision.objects.select_related("candidate", "projection")
                .filter(organization_id=organization.id, id=claim_id)
                .first()
            )
            if revision is None or not _accepted_revision_is_authorized(
                context, revision, projection=revision.projection
            ):
                return Response(
                    {"detail": "accepted claim not found"}, status=status.HTTP_404_NOT_FOUND
                )
            authority = knowledge_registry.authorities.get(revision.authority_key)
            if authority is None or authority.authority_type != "deterministic_policy":
                return _owner_handoff_response(revision.candidate)
            result = retract_accepted(
                context,
                projection_id=revision.projection_id,
                reason=reason,
                authority_key=revision.authority_key,
                authority_receipt_ref=f"organization-admin:{request.user.id}",
                idempotency_key=f"workspace-retract:{revision.projection_id}:{revision.id}",
                expected_current_revision_id=expected_id,
            )
            return Response(
                {
                    **result,
                    "review_href": (f"/api/v1/organization-knowledge/claims/{revision.id}/review/"),
                }
            )
        except KnowledgeCorrectionOwnerRequired as exc:
            return _owner_handoff_response(exc.candidate)
        except KnowledgeCurrentRevisionConflict as exc:
            return _stale_current_response(exc)
        except KnowledgeNotFound as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except KnowledgeIdempotencyConflict as exc:
            return Response(
                {"code": "idempotency_conflict", "detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        except KnowledgeServiceError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


def _deterministic_acceptance_route(claim_type: str) -> tuple[str, str] | None:
    claim_contract = knowledge_registry.claim_types.get(claim_type)
    if claim_contract is None or claim_contract.risk_class != "low":
        return None
    routes: list[tuple[str, str]] = []
    for publisher_key, publisher in knowledge_registry.publishers.items():
        if claim_type not in publisher.claim_types:
            continue
        for authority_key in publisher.authority_keys:
            authority = knowledge_registry.authorities.get(authority_key)
            if (
                authority is not None
                and authority.authority_type == "deterministic_policy"
                and claim_type in authority.claim_types
            ):
                routes.append((publisher_key, authority_key))
    return routes[0] if len(routes) == 1 else None


def _wiki_response(error: Exception) -> Response:
    if isinstance(error, ArticleConflictError):
        payload: dict[str, Any] = {"detail": str(error)}
        if error.existing_subject_key:
            payload["existing_page"] = {
                "subject_key": error.existing_subject_key,
                "title": error.existing_title,
            }
        return Response(payload, status=status.HTTP_409_CONFLICT)
    if isinstance(error, KnowledgeNotFound):
        return Response({"detail": str(error)}, status=status.HTTP_404_NOT_FOUND)
    if isinstance(error, KnowledgeIdempotencyConflict):
        return Response({"detail": str(error)}, status=status.HTTP_409_CONFLICT)
    return Response({"detail": str(error)}, status=status.HTTP_400_BAD_REQUEST)


class KnowledgeWikiIndexView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request):
        organization = _organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            raw_kind = str(request.query_params.get("kind") or "").strip()
            return Response(
                wiki_index(
                    _request_context(request, operation="wiki-index"),
                    offset=_wiki_page_offset(request.query_params.get("offset")),
                    limit=_page_size(
                        request.query_params.get("limit"),
                        default=WIKI_INDEX_PAGE_LIMIT,
                    ),
                    **({"kind": raw_kind} if raw_kind else {}),
                )
            )
        except (KnowledgeNotFound, KnowledgeIdempotencyConflict, KnowledgeServiceError) as exc:
            return _wiki_response(exc)


class KnowledgeWikiPageView(APIView):
    """Wiki page read and the living-wiki article save surface.

    GET is read-your-writes: a subject that is an accepted article, or that is
    missing from the snapshot, returns the ``wiki_article`` page envelope
    assembled from current revision bodies -- never a 404, never stale
    snapshot. The five snapshot-backed kinds keep their existing behavior.

    PUT upserts an article for that subject key (create-if-missing) through
    ``article_acceptance`` and returns exactly the same ``wiki_article``
    envelope GET would return post-save. An optional ``Idempotency-Key`` header
    makes a retried save replay instead of writing a second revision; without
    it every save writes a new revision.
    """

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request, subject_key):
        organization = _organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            return Response(
                _with_article_capability(
                    request,
                    _wiki_page_or_article(
                        _request_context(request, operation="wiki-page"),
                        subject_key,
                    ),
                )
            )
        except (KnowledgeNotFound, KnowledgeIdempotencyConflict, KnowledgeServiceError) as exc:
            return _wiki_response(exc)

    def put(self, request, subject_key):
        organization = _organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            context = _request_context(request, operation="wiki-page", write=True)
            if find_active_article(context.organization_id, subject_key) is None:
                if _wiki_snapshot_subject_present(context, subject_key):
                    return Response(
                        {
                            "detail": (
                                "This page is built from accepted knowledge and is "
                                "read-only here. Suggest a correction instead."
                            )
                        },
                        status=status.HTTP_405_METHOD_NOT_ALLOWED,
                    )
                if not _is_article_space_key(subject_key):
                    raise ArticleValidationError(
                        "articles are created at a bare page key; "
                        f"{subject_key!r} addresses a snapshot subject"
                    )
            data = request.data
            raw_expected = data.get("expected_current_revision") if (
                isinstance(data, Mapping) and "expected_current_revision" in data
            ) else _EXPECTED_UNSET
            expect_missing = raw_expected is None
            expected_receipt_id = (
                ""
                if raw_expected is None or raw_expected is _EXPECTED_UNSET
                else str(raw_expected).strip()
            )
            return Response(
                _with_article_capability(
                    request,
                    save_article(
                        context,
                        subject_key=subject_key,
                        title=str(data.get("title") or ""),
                        body=str(data.get("body") or ""),
                        idempotency_key=(
                            str(request.headers.get("Idempotency-Key") or "").strip()
                            or str(uuid.uuid4())
                        ),
                        observed_at=timezone.now(),
                        expect_missing=expect_missing,
                        expected_receipt_id=expected_receipt_id,
                        reason=str(data.get("reason") or ""),
                    )
                )
            )
        except (
            KnowledgeNotFound,
            KnowledgeIdempotencyConflict,
            KnowledgeServiceError,
            ArticleValidationError,
        ) as exc:
            return _wiki_response(exc)


def _revision_uuid(raw) -> uuid.UUID:
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError) as exc:
        raise KnowledgeNotFound("revision not found") from exc


class KnowledgeWikiRevisionListView(APIView):
    """Article revision history, newest first. Member read."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request, subject_key):
        if _organization(request) is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            return Response(
                list_article_revisions(
                    _request_context(request, operation="wiki-revisions"),
                    subject_key=subject_key,
                    offset=_wiki_page_offset(request.query_params.get("offset")),
                    limit=_page_size(request.query_params.get("limit"), default=50),
                )
            )
        except (KnowledgeNotFound, KnowledgeIdempotencyConflict, KnowledgeServiceError) as exc:
            return _wiki_response(exc)


class KnowledgeWikiRevisionDetailView(APIView):
    """One article revision with its title and body. Member read."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request, subject_key, revision_id):
        if _organization(request) is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            return Response(
                read_article_revision(
                    _request_context(request, operation="wiki-revision"),
                    subject_key=subject_key,
                    revision_id=revision_id,
                )
            )
        except (KnowledgeNotFound, KnowledgeIdempotencyConflict, KnowledgeServiceError) as exc:
            return _wiki_response(exc)


class KnowledgeWikiRevisionDiffView(APIView):
    """Line diff between two revisions: ``?from=<id>&to=<id>``. Member read."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request, subject_key):
        if _organization(request) is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            return Response(
                diff_article_revisions(
                    _request_context(request, operation="wiki-revision-diff"),
                    subject_key=subject_key,
                    from_revision_id=_revision_uuid(request.query_params.get("from")),
                    to_revision_id=_revision_uuid(request.query_params.get("to")),
                )
            )
        except (KnowledgeNotFound, KnowledgeIdempotencyConflict, KnowledgeServiceError) as exc:
            return _wiki_response(exc)


class KnowledgeWikiRevisionRestoreView(APIView):
    """Restore an old article revision as a NEW revision. Write; viewers get 403.

    Body (all optional): ``reason`` and ``expected_current_revision_id`` -- the
    ``revision_id`` the caller saw as current; a mismatch is a 409. An
    ``Idempotency-Key`` header makes a retried restore replay.
    """

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def post(self, request, subject_key, revision_id):
        if _organization(request) is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            data = request.data if isinstance(request.data, Mapping) else {}
            return Response(
                _with_article_capability(
                    request,
                    restore_article_revision(
                        _request_context(request, operation="wiki-revision-restore", write=True),
                        subject_key=subject_key,
                        revision_id=revision_id,
                        idempotency_key=(
                            str(request.headers.get("Idempotency-Key") or "").strip()
                            or str(uuid.uuid4())
                        ),
                        observed_at=timezone.now(),
                        expected_current_revision_id=str(
                            data.get("expected_current_revision_id") or ""
                        ),
                        reason=str(data.get("reason") or ""),
                    )
                )
            )
        except (
            KnowledgeNotFound,
            KnowledgeIdempotencyConflict,
            KnowledgeServiceError,
            ArticleValidationError,
        ) as exc:
            return _wiki_response(exc)


def _is_article_space_key(subject_key) -> bool:
    """True for bare page keys and ``article:`` keys -- the article namespace.

    A five-kind key parses as a snapshot subject address, which is not a
    creatable article space.
    """
    try:
        _parse_subject_key(subject_key)
    except KnowledgeNotFound:
        return True
    return False


def _wiki_snapshot_subject_present(context: KnowledgeRequestContext, subject_key) -> bool:
    try:
        _parse_subject_key(subject_key)
        snapshot = _require_snapshot(context)
        _snapshot_node_by_subject_key(context, snapshot, subject_key)
        return True
    except KnowledgeNotFound:
        return False


def _wiki_page_or_article(context: KnowledgeRequestContext, subject_key):
    """Read-your-writes page dispatch, reconciled with the cross-org boundary.

    Precedence, in order:

    1. An accepted article behind this address (articles are keyed by page
       slug, so any address form that page-slugs to it) is always served
       from its current revision body -- read-your-writes.
    2. An ``article:``-prefixed key is unambiguously the article namespace:
       the never-404 empty shell is its create affordance.
    3. A bare page key RESOLVES first (``resolve_subject_address``,
       caller-independently): an index-issued governed slug
       (wiki-subject-slugs.v1) resolves through the snapshot slug map and
       serves the SAME governed page kind/content/receipt as its wire key --
       and when the caller cannot read that subject it fails closed with the
       governed 404, exactly as the wire key does. Resolution before the
       fallback: the create shell can never shadow a governed subject.
    4. A bare page key that resolves to no governed subject keeps the empty
       article create shell (genuine article namespace, red-link create).
    5. A five-kind wire key absent from the serving snapshot keeps the
       generic 404 -- the cross-org non-leakage contract (a foreign subject
       must be indistinguishable from an absent one) and the designed empty
       state.
    6. A bare slug addressing more than one governed subject fails closed
       with ``KnowledgeSubjectAmbiguous`` -- generic 404, never a shell.

    PUT behavior is unchanged: ``_wiki_snapshot_subject_present`` still gates
    snapshot subjects read-only and ``_is_article_space_key`` still restricts
    article creation to bare/article keys. If an accepted article is later
    created at a bare key that collides with a governed slug, rule 1 wins
    (read-your-writes) while the governed wire key keeps serving the snapshot
    page -- the pre-repair contract, now explicit.
    """
    if find_active_article(context.organization_id, subject_key) is not None:
        return article_page_envelope(context, subject_key=subject_key)
    if _is_article_space_key(subject_key):
        if str(subject_key).strip().lower().startswith(ARTICLE_KEY_PREFIX):
            return article_page_envelope(context, subject_key=subject_key)
        # A bare page key can still be an index-issued governed slug
        # (wiki-subject-slugs.v1): resolve it through the snapshot slug map
        # before the article create shell applies, and never let a slug that
        # addresses several governed subjects fall through to that shell.
        try:
            snapshot = _require_snapshot(context)
        except KnowledgeNotFound:
            # No ready snapshot means no governed subject exists to resolve:
            # the bare key is article space, exactly as before.
            return article_page_envelope(context, subject_key=subject_key)
        resolved = resolve_subject_address(context, snapshot, subject_key)
        if resolved is None:
            return article_page_envelope(context, subject_key=subject_key)
        return wiki_page(context, subject_key=resolved)
    if _wiki_snapshot_subject_present(context, subject_key):
        return wiki_page(context, subject_key=subject_key)
    raise KnowledgeNotFound("wiki subject not found")


class KnowledgeWikiBacklinksView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request, subject_key):
        organization = _organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            return Response(
                wiki_backlinks(
                    _request_context(request, operation="wiki-backlinks"),
                    subject_key=subject_key,
                    offset=_wiki_page_offset(request.query_params.get("offset")),
                    limit=_page_size(
                        request.query_params.get("limit"),
                        default=WIKI_BACKLINK_LIMIT,
                    ),
                )
            )
        except (KnowledgeNotFound, KnowledgeIdempotencyConflict, KnowledgeServiceError) as exc:
            return _wiki_response(exc)


class KnowledgeGraphNeighborhoodView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request, node_id):
        organization = _organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            return Response(
                graph_neighborhood(
                    _request_context(request, operation="graph-neighborhood"),
                    node_id=node_id,
                    depth=_wiki_int_param(
                        request.query_params.get("depth"), default=NEIGHBORHOOD_MAX_DEPTH
                    ),
                    node_cap=_wiki_int_param(
                        request.query_params.get("node_cap"), default=NEIGHBORHOOD_NODE_CAP
                    ),
                )
            )
        except (KnowledgeNotFound, KnowledgeIdempotencyConflict, KnowledgeServiceError) as exc:
            return _wiki_response(exc)


class KnowledgeWikiCorrectionView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def post(self, request, subject_key):
        organization = _organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            return Response(
                propose_correction(
                    _request_context(request, operation="wiki-correction", write=True),
                    subject_key=subject_key,
                    note=str(request.data.get("note") or ""),
                    flagged_claim=str(request.data.get("flagged_claim") or ""),
                )
            )
        except (KnowledgeNotFound, KnowledgeIdempotencyConflict, KnowledgeServiceError) as exc:
            return _wiki_response(exc)


class KnowledgeWikiExportView(APIView):
    """One read-only Brain export zip per request (organization admins only)."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request):
        organization = _organization(request)
        if organization is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            kinds = selected_export_kinds(request.data.get("kinds") if request.data else None)
            export = build_wiki_export(
                _request_context(request, operation="wiki-export"),
                kinds=kinds,
            )
        except WikiExportRateLimited as exc:
            return Response(
                {
                    "detail": str(exc),
                    "limit": "rate_per_hour",
                    "per_kind_counts": exc.per_kind_counts,
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        except WikiExportLimitError as exc:
            return Response(
                {
                    "detail": str(exc),
                    "limit": exc.limit,
                    "per_kind_counts": exc.per_kind_counts,
                },
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        except (KnowledgeNotFound, KnowledgeIdempotencyConflict, KnowledgeServiceError) as exc:
            return _wiki_response(exc)
        response = StreamingHttpResponse(export.stream_chunks(), content_type="application/zip")
        response["Content-Disposition"] = 'attachment; filename="brain-export.zip"'
        response["Content-Length"] = str(export.zip_bytes)
        response["X-Brain-Export-Hash"] = export.export_hash
        return response


def _wiki_page_offset(value: Any) -> int:
    if value in (None, ""):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise KnowledgeServiceError("offset must be a non-negative integer") from exc
    if parsed < 0:
        raise KnowledgeServiceError("offset must be a non-negative integer")
    return parsed


def _wiki_int_param(value: Any, *, default: int) -> int:
    if value in (None, ""):
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise KnowledgeServiceError("numeric parameter must be an integer") from exc


class KnowledgeOpenLoopsView(APIView):
    """One paged, bounded, receipted list of what the Brain waits on a person for.

    Organization-admin only: the strictest permission among its sources (the
    identity review source is admin-only). See ``open_loops.py`` for the
    source inventory and the grant rule; the contract section is
    ``docs/contracts/organization-knowledge/README.md`` (## Open loops).
    """

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def get(self, request):
        if _organization(request) is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            limit = parse_open_loops_limit(request.query_params.get("limit"))
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        try:
            return Response(
                open_loops_page(
                    _request_context(request, operation="open-loops-list"),
                    limit=limit,
                    cursor=str(request.query_params.get("cursor") or "").strip(),
                )
            )
        except KnowledgeCursorStale as exc:
            return Response(
                {"code": "stale_review_set", "detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        except KnowledgeServiceError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


__all__ = [
    "KnowledgeAccessGrantDecisionView",
    "KnowledgeAccessGrantView",
    "KnowledgeCandidateDecisionView",
    "KnowledgeCandidateTriageView",
    "KnowledgeGraphNeighborhoodView",
    "KnowledgeIdentityReviewTriageView",
    "KnowledgeCandidateDetailView",
    "KnowledgeCandidateListView",
    "KnowledgeClaimDecisionView",
    "KnowledgeClaimDetailView",
    "KnowledgeClaimReviewView",
    "KnowledgeConflictListView",
    "KnowledgeIdentityReviewDecisionView",
    "KnowledgeIdentityReviewDetailView",
    "KnowledgeIdentityReviewListView",
    "KnowledgeOpenLoopsView",
    "KnowledgeWikiCorrectionView",
    "KnowledgeWikiExportView",
    "KnowledgeWikiIndexView",
    "KnowledgeWikiPageView",
    "KnowledgeWikiBacklinksView",
    "KnowledgeWorkspaceView",
]


class KnowledgeOkfDropView(APIView):
    """Admit one OKF zip drop: as candidate proposals or as Company Brain pages.

    Organization admins only (the same bar as the candidate decision views). The
    request body is capped at the lane's bundle limit; the drop is atomic, and a
    refusal is a typed ``code`` with nothing written. Proposals then flow through
    the existing review surfaces: candidates through ``candidates/`` and its
    decision view, Brain pages through the Brain review queue.
    """

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]
    KINDS = ("candidates", "brain_pages")

    def post(self, request):
        if _organization(request) is None:
            return Response(
                {"detail": "Organization access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        kind = str(request.data.get("kind") or "candidates").strip()
        if kind not in self.KINDS:
            return Response(
                {"code": "okf_kind_unsupported", "detail": f"kind must be one of {', '.join(self.KINDS)}."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        upload = request.FILES.get("drop")
        if upload is None:
            return Response(
                {"code": "okf_drop_missing", "detail": "Attach the OKF zip as the 'drop' file."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if upload.size > OKF_MAX_BUNDLE_BYTES:
            return Response(
                {
                    "code": "okf_bound_exceeded",
                    "detail": f"The drop exceeds the {OKF_MAX_BUNDLE_BYTES}-byte limit.",
                },
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        context = _request_context(request, operation="okf-drop", write=True)
        try:
            bundle_bytes = upload.read()
            if kind == "brain_pages":
                return Response(ingest_brain_drop(context, bundle_bytes), status=status.HTTP_201_CREATED)
            return Response(ingest_okf_drop(context, bundle_bytes), status=status.HTTP_201_CREATED)
        except zipfile.BadZipFile:
            return Response(
                {"code": "okf_malformed_document", "detail": "The drop is not a valid zip file."},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )
        except OkfProfileError as exc:
            return Response(
                {"code": exc.code, "detail": str(exc)},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )
        except KnowledgeAuthorizationError as exc:
            return Response({"code": "forbidden", "detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except KnowledgeServiceError as exc:
            return Response({"code": "knowledge_error", "detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
