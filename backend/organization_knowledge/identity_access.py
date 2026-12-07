"""Provider-neutral access-policy and reversible identity runtime."""

from __future__ import annotations

import time
import uuid
from datetime import datetime
from typing import Any, Mapping, Sequence

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias

from .models import (
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRevision,
    KnowledgeAccessPolicy,
    KnowledgeAccessReceipt,
    KnowledgeEvidence,
    KnowledgeIdentityProjection,
    KnowledgeIdentityRevision,
)
from .object_types import load_organization_labels, require_object_type
from .services import (
    KnowledgeIdempotencyConflict,
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _normalize,
    _parse_observed_at,
    _request_hash,
    _sha256,
    _validate_context,
)

_IDENTITY_CHAIN_MAX_HOPS = 20
_QTC_ORDER_AUTHORITY_KEY = "qtc_order_domain_authority"
_QTC_ORDER_IDENTIFIER_TYPE = "crm_deal_id"
_QTC_ORDER_MATCH_LIMIT = 20


def publish_access_policy(
    context: KnowledgeRequestContext,
    *,
    policy_ref: str,
    required_grants: Sequence[str],
    authority_key: str,
    authority_receipt_ref: str,
    idempotency_key: str,
    parent_policy_ref: str = "",
) -> dict[str, Any]:
    """Append a provider-neutral ACL policy revision with explicit lineage."""

    _validate_context(context, write=True)
    policy_ref = _normalize(policy_ref, "policy_ref", max_length=255)
    authority_key = _normalize(authority_key, "authority_key", max_length=120)
    authority_receipt_ref = _normalize(
        authority_receipt_ref, "authority_receipt_ref", max_length=512
    )
    idempotency_key = _normalize(idempotency_key, "idempotency_key", max_length=255)
    grants = tuple(
        sorted(
            {
                _normalize(value, "required_grant", max_length=255)
                for value in required_grants
            }
        )
    )
    if not grants:
        raise KnowledgeServiceError("access policy requires at least one grant")
    parent_ref = str(parent_policy_ref or "").strip()
    request_hash = _request_hash(
        "publish_access_policy",
        policy_ref,
        grants,
        authority_key,
        authority_receipt_ref,
        parent_ref,
    )
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        replay = _existing_replay(
            context,
            operation="publish_access_policy",
            request_hash=request_hash,
        )
        if replay is not None:
            return _with_receipt(*replay)
        previous_idempotent = KnowledgeAccessPolicy.all_objects.filter(
            organization_id=context.organization_id,
            idempotency_key=idempotency_key,
        ).first()
        if previous_idempotent is not None:
            if previous_idempotent.request_hash != request_hash:
                raise KnowledgeIdempotencyConflict("access policy mismatch")
            policy = previous_idempotent
        else:
            parent = None
            if parent_ref:
                parent = (
                    KnowledgeAccessPolicy.all_objects.filter(
                        organization_id=context.organization_id,
                        policy_ref=parent_ref,
                    )
                    .order_by("-version", "-id")
                    .first()
                )
                if parent is None:
                    raise KnowledgeNotFound("parent access policy not found")
            current = (
                KnowledgeAccessPolicy.all_objects.filter(
                    organization_id=context.organization_id,
                    policy_ref=policy_ref,
                )
                .order_by("-version", "-id")
                .first()
            )
            version = current.version + 1 if current is not None else 1
            payload = {
                "policy_ref": policy_ref,
                "version": version,
                "required_grants": grants,
                "authority_key": authority_key,
                "authority_receipt_ref": authority_receipt_ref,
                "parent_policy_hash": parent.policy_hash if parent else "",
            }
            policy = KnowledgeAccessPolicy.all_objects.create(
                organization_id=context.organization_id,
                policy_ref=policy_ref,
                version=version,
                required_grants=list(grants),
                authority_key=authority_key,
                authority_receipt_ref=authority_receipt_ref,
                parent_policy=parent,
                policy_hash=_sha256(payload),
                request_hash=request_hash,
                idempotency_key=idempotency_key,
            )
        result = {
            "policy_id": str(policy.id),
            "policy_ref": policy.policy_ref,
            "version": policy.version,
            "policy_hash": policy.policy_hash,
            "required_grants": policy.required_grants,
            "parent_policy_id": (
                str(policy.parent_policy_id) if policy.parent_policy_id else None
            ),
        }
        row = _record_result(
            context,
            operation="publish_access_policy",
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=1,
        )
    return _with_receipt(result, row)


def _access_policy_for_publication(
    context: KnowledgeRequestContext,
    access_policy_ref: str,
) -> KnowledgeAccessPolicy | None:
    normalized = str(access_policy_ref or "").strip()
    if not normalized:
        return None
    policy = (
        KnowledgeAccessPolicy.all_objects.filter(
            organization_id=context.organization_id,
            policy_ref=normalized,
        )
        .order_by("-version", "-id")
        .first()
    )
    if policy is None:
        raise KnowledgeNotFound("access policy not found")
    return policy


def _authorized_projections(context: KnowledgeRequestContext, *, live: bool = False):
    """Apply inherited ACLs entirely from server-issued trusted context.

    ``live=True`` evaluates the dependency predicate in SQL instead of the
    per-request memo. Replay guards pass it: a replay reuses the caller's request
    id, so a memo entry can predate a retraction (#3619).
    """

    from .reflection_dependencies import (
        unavailable_candidate_id_list,
        unavailable_candidate_ids,
    )

    unavailable = (
        unavailable_candidate_ids(context) if live else unavailable_candidate_id_list(context)
    )
    authorized = AcceptedKnowledgeProjection.objects.filter(
        organization_id=context.organization_id,
    ).filter(
        Q(required_access_grants=[])
        | Q(required_access_grants__contained_by=list(context.access_grants))
    )
    if not live and not unavailable:
        return authorized
    unavailable_revisions = (
        AcceptedKnowledgeRevision.objects.filter(
            organization_id=context.organization_id,
            candidate_id__in=unavailable,
        )
        .values("id")
        .order_by()
    )
    return authorized.exclude(current_revision_id__in=unavailable_revisions)


def _subject_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    authority = row.get("authority") or row.get("authority_ref")
    if not isinstance(authority, Mapping):
        raise KnowledgeServiceError("subject authority must be an object")
    return {
        "object_type": _normalize(
            row.get("object_type"), "subject.object_type", max_length=120
        ),
        "canonical_id": _normalize(
            row.get("canonical_id"), "subject.canonical_id", max_length=512
        ),
        "authority": {
            "authority_type": _normalize(
                authority.get("authority_type"),
                "subject.authority.authority_type",
                max_length=40,
            ),
            "authority_key": _normalize(
                authority.get("authority_key"),
                "subject.authority.authority_key",
                max_length=120,
            ),
            "authority_ref": _normalize(
                authority.get("authority_ref"),
                "subject.authority.authority_ref",
                max_length=512,
            ),
        },
    }


def _identity_lineage(row: KnowledgeIdentityRevision) -> dict[str, Any]:
    result = {
        "identity_revision_id": str(row.id),
        "event_type": row.event_type,
        "before_subjects": row.before_subjects,
        "after_subjects": row.after_subjects,
        "decision_authority": row.decision_authority,
        "decision_receipt_ref": row.decision_receipt_ref,
        "effective_at": row.effective_at.isoformat(),
        "reversible": True,
    }
    if row.reversal_of_id:
        result["reversal_of_identity_revision_id"] = str(row.reversal_of_id)
    return result


def _identity_subject(projection: KnowledgeIdentityProjection) -> dict[str, Any]:
    return {
        "object_type": projection.object_type,
        "canonical_id": projection.canonical_id,
        "authority": dict(projection.authority),
    }


def _subject_key(subject: Mapping[str, Any]) -> tuple[str, ...]:
    authority = subject["authority"]
    return (
        str(subject["object_type"]),
        str(subject["canonical_id"]),
        str(authority["authority_type"]),
        str(authority["authority_key"]),
        str(authority["authority_ref"]),
    )


def _require_unique_subjects(subjects: Sequence[Mapping[str, Any]], label: str) -> None:
    keys = [_subject_key(subject) for subject in subjects]
    if len(keys) != len(set(keys)):
        raise KnowledgeServiceError(f"{label} must not contain duplicate subjects")


def _parse_evidence_ref(value: Mapping[str, Any]) -> tuple[uuid.UUID, datetime]:
    if not isinstance(value, Mapping):
        raise KnowledgeServiceError("evidence reference must be an object")
    try:
        evidence_id = uuid.UUID(str(value.get("evidence_id") or ""))
    except (TypeError, ValueError) as exc:
        raise KnowledgeNotFound("identity evidence not found") from exc
    try:
        observed_at = datetime.fromisoformat(
            str(value.get("observed_at") or "").replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise KnowledgeServiceError("identity evidence observed_at is invalid") from exc
    return evidence_id, _parse_observed_at(observed_at)


def _validated_evidence_refs(
    context: KnowledgeRequestContext,
    evidence_refs: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    if isinstance(evidence_refs, (str, bytes)) or not evidence_refs:
        raise KnowledgeServiceError("identity decision requires evidence")
    parsed = [_parse_evidence_ref(value) for value in evidence_refs]
    if len({evidence_id for evidence_id, _observed_at in parsed}) != len(parsed):
        raise KnowledgeServiceError("identity evidence must not contain duplicates")
    rows = {
        row.id: row
        for row in KnowledgeEvidence.all_objects.filter(
            organization_id=context.organization_id,
            id__in=[evidence_id for evidence_id, _observed_at in parsed],
        ).select_related("revision__knowledge_object")
    }
    validated: list[dict[str, Any]] = []
    for value, (evidence_id, observed_at) in zip(evidence_refs, parsed, strict=True):
        row = rows.get(evidence_id)
        if row is None:
            raise KnowledgeNotFound("identity evidence not found")
        if (
            row.source_type != str(value.get("source_type") or "").strip()
            or row.source_ref != str(value.get("source_ref") or "").strip()
            or row.observed_at != observed_at
        ):
            raise KnowledgeServiceError(
                "identity evidence does not match its source record"
            )
        validated.append(
            {
                "evidence_id": str(row.id),
                "source_type": row.source_type,
                "source_ref": row.source_ref,
                "observed_at": row.observed_at.isoformat(),
            }
        )
    return validated


def _identity_idempotent_replay(
    context: KnowledgeRequestContext,
    *,
    operation: str,
    idempotency_key: str,
    request_hash: str,
) -> tuple[dict[str, Any], KnowledgeAccessReceipt] | None:
    receipt = (
        KnowledgeAccessReceipt.all_objects.filter(
            organization_id=context.organization_id,
            operation=operation,
            metadata__identity_idempotency_key=idempotency_key,
        )
        .order_by("created_at", "id")
        .first()
    )
    if receipt is None:
        event = KnowledgeIdentityRevision.all_objects.filter(
            organization_id=context.organization_id,
            idempotency_key=idempotency_key,
        ).first()
        if event is not None:
            if event.request_hash != request_hash:
                raise KnowledgeIdempotencyConflict("identity operation mismatch")
            receipt = (
                KnowledgeAccessReceipt.all_objects.filter(
                    organization_id=context.organization_id,
                    operation=operation,
                    result_payload__identity_revision_id=str(event.id),
                )
                .order_by("created_at", "id")
                .first()
            )
    if receipt is None:
        return None
    if receipt.request_hash != request_hash:
        raise KnowledgeIdempotencyConflict("identity operation mismatch")
    if not isinstance(receipt.result_payload, Mapping):
        raise KnowledgeIdempotencyConflict("identity replay result is unavailable")
    if receipt.result_hash and receipt.result_hash != _sha256(receipt.result_payload):
        raise KnowledgeIdempotencyConflict("stored identity result hash is invalid")
    return dict(receipt.result_payload), receipt


def _follow_identity_chain(
    context: KnowledgeRequestContext,
    projection: KnowledgeIdentityProjection,
    *,
    object_type: str,
) -> tuple[KnowledgeIdentityProjection, list[KnowledgeIdentityRevision]]:
    visited: set[uuid.UUID] = set()
    lineage: list[KnowledgeIdentityRevision] = []
    current = projection
    for _hop in range(_IDENTITY_CHAIN_MAX_HOPS + 1):
        if current.id in visited:
            raise KnowledgeServiceError("identity merge lineage contains a cycle")
        visited.add(current.id)
        if current.current_revision_id:
            event = KnowledgeIdentityRevision.all_objects.filter(
                organization_id=context.organization_id,
                id=current.current_revision_id,
            ).first()
            if event is None or event.object_type != object_type:
                raise KnowledgeServiceError("identity merge lineage is invalid")
            if all(existing.id != event.id for existing in lineage):
                lineage.append(event)
        if current.status == KnowledgeIdentityProjection.Status.ACTIVE:
            if current.merged_into_id:
                raise KnowledgeServiceError(
                    "active identity has an invalid merge target"
                )
            if not current.current_revision_id:
                raise KnowledgeServiceError("active identity has no current revision")
            return current, lineage
        if current.status != KnowledgeIdentityProjection.Status.MERGED:
            raise KnowledgeServiceError("identity merge lineage has an invalid status")
        if not current.merged_into_id:
            raise KnowledgeServiceError("merged identity has no target")
        next_projection = (
            KnowledgeIdentityProjection.all_objects.select_for_update()
            .filter(
                organization_id=context.organization_id,
                object_type=object_type,
                id=current.merged_into_id,
            )
            .first()
        )
        if next_projection is None:
            raise KnowledgeServiceError("identity merge target is invalid")
        current = next_projection
    raise KnowledgeServiceError("identity merge lineage exceeds the 20-hop limit")


def _follow_identity_chain_read_only(
    context: KnowledgeRequestContext,
    projection: KnowledgeIdentityProjection,
    *,
    object_type: str,
) -> KnowledgeIdentityProjection:
    """Resolve current merge lineage without locking or creating identity rows."""

    visited: set[uuid.UUID] = set()
    current = projection
    for _hop in range(_IDENTITY_CHAIN_MAX_HOPS + 1):
        if current.id in visited:
            raise KnowledgeServiceError("identity merge lineage contains a cycle")
        visited.add(current.id)
        if not current.current_revision_id:
            raise KnowledgeServiceError("identity merge lineage has no current revision")
        current_revision = KnowledgeIdentityRevision.all_objects.filter(
            organization_id=context.organization_id,
            id=current.current_revision_id,
            object_type=object_type,
        ).first()
        if current_revision is None:
            raise KnowledgeServiceError("identity merge lineage is invalid")
        if current.status == KnowledgeIdentityProjection.Status.ACTIVE:
            if current.merged_into_id:
                raise KnowledgeServiceError("active identity has an invalid merge target")
            return current
        if current.status != KnowledgeIdentityProjection.Status.MERGED:
            raise KnowledgeServiceError("identity merge lineage has an invalid status")
        if not current.merged_into_id:
            raise KnowledgeServiceError("merged identity has no target")
        next_projection = KnowledgeIdentityProjection.all_objects.filter(
            organization_id=context.organization_id,
            object_type=object_type,
            id=current.merged_into_id,
        ).first()
        if next_projection is None:
            raise KnowledgeServiceError("identity merge target is invalid")
        current = next_projection
    raise KnowledgeServiceError("identity merge lineage exceeds the 20-hop limit")


def resolve_order_anchor_from_crm_deal(
    context: KnowledgeRequestContext,
    *,
    crm_deal_id: str,
) -> dict[str, Any] | None:
    """Resolve one exact QTC CRM deal alias to its current canonical order.

    This is a read-only projection lookup. It never creates or revises identity
    state, and it returns no anchor when the authority-qualified alias is absent
    or resolves to more than one current canonical order.
    """

    _validate_context(context, write=False)
    normalized_deal_id = _normalize(crm_deal_id, "crm_deal_id", max_length=120)
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        source_matches = list(
            KnowledgeIdentityProjection.all_objects.filter(
                organization_id=context.organization_id,
                object_type="order",
                authority__authority_key=_QTC_ORDER_AUTHORITY_KEY,
                identifiers__contains={
                    _QTC_ORDER_IDENTIFIER_TYPE: normalized_deal_id,
                },
                status__in=(
                    KnowledgeIdentityProjection.Status.ACTIVE,
                    KnowledgeIdentityProjection.Status.MERGED,
                ),
            ).order_by("canonical_id", "id")[: _QTC_ORDER_MATCH_LIMIT + 1]
        )
        if not source_matches or len(source_matches) > _QTC_ORDER_MATCH_LIMIT:
            return None
        current_matches = {
            terminal.id: terminal
            for terminal in (
                _follow_identity_chain_read_only(
                    context,
                    source,
                    object_type="order",
                )
                for source in source_matches
            )
        }
        if len(current_matches) != 1:
            return None
        current = next(iter(current_matches.values()))
        return {
            "object_type": "order",
            "canonical_id": current.canonical_id,
            "external_ids": [
                {
                    "authority": _QTC_ORDER_AUTHORITY_KEY,
                    "external_id": f"{_QTC_ORDER_IDENTIFIER_TYPE}:{normalized_deal_id}",
                }
            ],
        }


def resolve_identity_projection(
    context: KnowledgeRequestContext,
    *,
    object_type: str,
    resolver: Mapping[str, Any],
    identity_hints: Sequence[Mapping[str, Any]],
    max_candidates: int,
    idempotency_key: str,
) -> dict[str, Any]:
    """Resolve authority-qualified identifiers through current merge lineage."""

    _validate_context(context, write=True)
    object_type = _normalize(object_type, "object_type", max_length=120)
    # The identity authority carries the same vocabulary as every other write
    # path: an undeclared subject type is refused by name, not resolved.
    require_object_type(
        object_type,
        labels=load_organization_labels(context.organization_id),
    )
    idempotency_key = _normalize(idempotency_key, "idempotency_key", max_length=255)
    if isinstance(max_candidates, bool) or not 1 <= int(max_candidates) <= 20:
        raise KnowledgeServiceError("max_candidates must be between 1 and 20")
    if not isinstance(resolver, Mapping):
        raise KnowledgeServiceError("resolver must be an object")
    normalized_resolver = {
        key: _normalize(resolver.get(key), f"resolver.{key}", max_length=120)
        for key in ("resolver_key", "resolver_version", "policy_key", "policy_version")
    }
    if isinstance(identity_hints, (str, bytes)) or not isinstance(
        identity_hints, Sequence
    ):
        raise KnowledgeServiceError("identity_hints must be a list")
    normalized_hints: list[dict[str, Any]] = []
    for hint in identity_hints:
        if not isinstance(hint, Mapping):
            raise KnowledgeServiceError("identity hint must be an object")
        evidence_refs = hint.get("evidence_refs")
        if (
            isinstance(evidence_refs, (str, bytes))
            or not isinstance(evidence_refs, Sequence)
            or not evidence_refs
        ):
            raise KnowledgeServiceError("identity hint requires evidence")
        normalized_hints.append(
            {
                "authority_key": _normalize(
                    hint.get("authority_key"), "authority_key", max_length=120
                ),
                "identifier_type": _normalize(
                    hint.get("identifier_type"), "identifier_type", max_length=120
                ),
                "identifier_value": _normalize(
                    hint.get("identifier_value"), "identifier_value", max_length=512
                ),
                "evidence_refs": list(evidence_refs),
            }
        )
    request_hash = _request_hash(
        "resolve_identity",
        object_type,
        normalized_resolver,
        normalized_hints,
        int(max_candidates),
        idempotency_key,
    )
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        replay = _existing_replay(
            context, operation="resolve_identity", request_hash=request_hash
        )
        if replay is not None:
            return _with_receipt(*replay)
        replay = _identity_idempotent_replay(
            context,
            operation="resolve_identity",
            idempotency_key=idempotency_key,
            request_hash=request_hash,
        )
        if replay is not None:
            return _with_receipt(*replay)

        for hint in normalized_hints:
            hint["evidence_refs"] = _validated_evidence_refs(
                context,
                hint["evidence_refs"],
            )
        strong = [
            hint
            for hint in normalized_hints
            if hint["identifier_type"] != "display_name"
        ]
        if not strong:
            result = {
                "disposition": "rejected",
                "resolver": normalized_resolver,
                "candidates": [],
                "lineage": [],
                "reason": "strong_identifier_required",
            }
        else:
            query = Q()
            for hint in strong:
                query |= Q(
                    authority__authority_key=hint["authority_key"],
                    identifiers__contains={
                        hint["identifier_type"]: hint["identifier_value"]
                    },
                )
            source_matches = list(
                KnowledgeIdentityProjection.all_objects.select_for_update()
                .filter(
                    query,
                    organization_id=context.organization_id,
                    object_type=object_type,
                    status__in=(
                        KnowledgeIdentityProjection.Status.ACTIVE,
                        KnowledgeIdentityProjection.Status.MERGED,
                    ),
                )
                .order_by("canonical_id", "id")[: int(max_candidates) + 1]
            )
            resolved: dict[uuid.UUID, dict[str, Any]] = {}
            all_lineage: list[KnowledgeIdentityRevision] = []
            for source in source_matches:
                terminal, lineage = _follow_identity_chain(
                    context, source, object_type=object_type
                )
                all_lineage.extend(
                    event
                    for event in lineage
                    if all(existing.id != event.id for existing in all_lineage)
                )
                matched_hints = [
                    hint
                    for hint in strong
                    if source.authority.get("authority_key") == hint["authority_key"]
                    and source.identifiers.get(hint["identifier_type"])
                    == hint["identifier_value"]
                ]
                record = resolved.setdefault(
                    terminal.id,
                    {
                        "projection": terminal,
                        "matched_identifier_types": set(),
                        "evidence_refs": {},
                    },
                )
                record["matched_identifier_types"].update(
                    hint["identifier_type"] for hint in matched_hints
                )
                for hint in matched_hints:
                    for evidence_ref in hint["evidence_refs"]:
                        record["evidence_refs"][
                            evidence_ref["evidence_id"]
                        ] = evidence_ref

            ordered = sorted(
                resolved.values(),
                key=lambda record: (
                    record["projection"].canonical_id,
                    str(record["projection"].id),
                ),
            )
            candidates = [
                {
                    "subject": _identity_subject(record["projection"]),
                    "match_strength": "exact",
                    "matched_identifier_types": sorted(
                        record["matched_identifier_types"]
                    ),
                    "evidence_refs": list(record["evidence_refs"].values()),
                }
                for record in ordered[: int(max_candidates)]
            ]
            if len(ordered) == 1:
                terminal = ordered[0]["projection"]
                result = {
                    "disposition": "exact",
                    "resolver": normalized_resolver,
                    "canonical_subject": _identity_subject(terminal),
                    "candidates": candidates,
                    "identity_revision_id": str(terminal.current_revision_id),
                    "lineage": [_identity_lineage(event) for event in all_lineage],
                }
            elif ordered:
                result = {
                    "disposition": "ambiguous",
                    "resolver": normalized_resolver,
                    "candidates": candidates,
                    "lineage": [_identity_lineage(event) for event in all_lineage],
                }
            else:
                authority_keys = {hint["authority_key"] for hint in strong}
                canonical_id = strong[0]["identifier_value"]
                if len(authority_keys) != 1:
                    result = {
                        "disposition": "unmatched",
                        "resolver": normalized_resolver,
                        "candidates": [],
                        "lineage": [],
                        "reason": "conflicting_identifier_authorities",
                    }
                else:
                    first = strong[0]
                    authority = {
                        "authority_type": "registered_identity_policy",
                        "authority_key": first["authority_key"],
                        "authority_ref": (
                            f"{normalized_resolver['policy_key']}@"
                            f"{normalized_resolver['policy_version']}"
                        ),
                    }
                    collision = (
                        KnowledgeIdentityProjection.all_objects.select_for_update()
                        .filter(
                            organization_id=context.organization_id,
                            object_type=object_type,
                            canonical_id=canonical_id,
                            authority=authority,
                        )
                        .exists()
                    )
                    if collision:
                        result = {
                            "disposition": "rejected",
                            "resolver": normalized_resolver,
                            "candidates": [],
                            "lineage": [],
                            "reason": "authority_qualified_identity_conflict",
                        }
                    else:
                        projection = KnowledgeIdentityProjection.all_objects.create(
                            organization_id=context.organization_id,
                            object_type=object_type,
                            canonical_id=canonical_id,
                            authority=authority,
                            identifiers={
                                hint["identifier_type"]: hint["identifier_value"]
                                for hint in strong
                            },
                        )
                        subject = _identity_subject(projection)
                        event = KnowledgeIdentityRevision.all_objects.create(
                            organization_id=context.organization_id,
                            event_type=KnowledgeIdentityRevision.EventType.RESOLVED,
                            object_type=object_type,
                            before_subjects=[],
                            after_subjects=[subject],
                            decision_authority=authority,
                            decision_receipt_ref=(
                                f"identity-resolution:{context.request_id}"
                            ),
                            evidence_refs=[
                                evidence
                                for hint in strong
                                for evidence in hint["evidence_refs"]
                            ],
                            effective_at=timezone.now(),
                            resolver=normalized_resolver,
                            request_hash=request_hash,
                            idempotency_key=idempotency_key,
                        )
                        projection.current_revision_id = event.id
                        projection.save(
                            update_fields=["current_revision_id", "updated_at"]
                        )
                        result = {
                            "disposition": "exact",
                            "resolver": normalized_resolver,
                            "canonical_subject": subject,
                            "candidates": [],
                            "identity_revision_id": str(event.id),
                            "lineage": [_identity_lineage(event)],
                        }
        row = _record_result(
            context,
            operation="resolve_identity",
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=len(result["candidates"]),
            metadata={"identity_idempotency_key": idempotency_key},
        )
    return _with_receipt(result, row)


def revise_identity_projection(
    context: KnowledgeRequestContext,
    *,
    object_type: str,
    resolver: Mapping[str, Any],
    decision: Mapping[str, Any],
    idempotency_key: str,
) -> dict[str, Any]:
    """Apply a validated reversible merge or exact inverse split."""

    _validate_context(context, write=True)
    object_type = _normalize(object_type, "object_type", max_length=120)
    # A merge or split names the same subject class every other write path
    # names; an undeclared label is refused instead of becoming an orphan strand.
    require_object_type(
        object_type,
        labels=load_organization_labels(context.organization_id),
    )
    idempotency_key = _normalize(idempotency_key, "idempotency_key", max_length=255)
    if not isinstance(resolver, Mapping):
        raise KnowledgeServiceError("resolver must be an object")
    normalized_resolver = {
        key: _normalize(resolver.get(key), f"resolver.{key}", max_length=120)
        for key in ("resolver_key", "resolver_version", "policy_key", "policy_version")
    }
    if not isinstance(decision, Mapping):
        raise KnowledgeServiceError("identity decision must be an object")
    decision_type = str(decision.get("decision_type") or "").strip()
    if decision_type not in {"merge", "split"}:
        raise KnowledgeServiceError("identity decision must be merge or split")
    before = [_subject_payload(row) for row in decision.get("before_subjects", [])]
    after = [_subject_payload(row) for row in decision.get("after_subjects", [])]
    _require_unique_subjects(before, "before_subjects")
    _require_unique_subjects(after, "after_subjects")
    if any(subject["object_type"] != object_type for subject in [*before, *after]):
        raise KnowledgeServiceError(
            "identity subjects must match the decision object type"
        )
    if (
        decision_type == "merge"
        and (
            len(before) < 2
            or len(after) != 1
            or _subject_key(after[0]) not in {_subject_key(row) for row in before}
        )
    ) or (decision_type == "split" and (len(before) != 1 or len(after) < 2)):
        raise KnowledgeServiceError("identity decision cardinality is invalid")
    raw_authority = decision.get("decision_authority")
    if not isinstance(raw_authority, Mapping):
        raise KnowledgeServiceError("decision authority must be an object")
    authority = {
        key: _normalize(
            raw_authority.get(key), f"decision_authority.{key}", max_length=512
        )
        for key in ("authority_type", "authority_key", "authority_ref")
    }
    receipt_ref = _normalize(
        decision.get("decision_receipt_ref"), "decision_receipt_ref", max_length=512
    )
    if (
        authority["authority_type"] == "human"
        and not str(decision.get("human_review_receipt_ref") or "").strip()
    ):
        raise KnowledgeServiceError("human identity decision requires review receipt")
    raw_effective_at = decision.get("effective_at")
    try:
        effective_at = _parse_observed_at(
            raw_effective_at
            if isinstance(raw_effective_at, datetime)
            else datetime.fromisoformat(str(raw_effective_at).replace("Z", "+00:00"))
        )
    except ValueError as exc:
        raise KnowledgeServiceError(
            "identity decision effective_at is invalid"
        ) from exc
    reversal_id = str(decision.get("reversal_of_identity_revision_id") or "").strip()
    if decision_type == "split" and not reversal_id:
        raise KnowledgeServiceError("split requires merge reversal lineage")
    evidence_refs = list(decision.get("evidence_refs") or ())
    review_reason = str(decision.get("_review_reason") or "").strip()
    request_hash = _request_hash(
        f"{decision_type}_identity",
        object_type,
        normalized_resolver,
        {
            "decision_type": decision_type,
            "before_subjects": before,
            "after_subjects": after,
            "decision_authority": authority,
            "decision_receipt_ref": receipt_ref,
            "evidence_refs": evidence_refs,
            "effective_at": effective_at.isoformat(),
            "reversal_of_identity_revision_id": reversal_id,
            "review_reason": review_reason,
        },
        idempotency_key,
    )
    operation = f"{decision_type}_identity"
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        replay = _existing_replay(
            context, operation=operation, request_hash=request_hash
        )
        if replay is not None:
            return _with_receipt(*replay)
        replay = _identity_idempotent_replay(
            context,
            operation=operation,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
        )
        if replay is not None:
            return _with_receipt(*replay)
        evidence_refs = _validated_evidence_refs(context, evidence_refs)

        reversal = None
        if reversal_id:
            try:
                reversal_uuid = uuid.UUID(reversal_id)
            except ValueError as exc:
                raise KnowledgeNotFound("identity revision not found") from exc
            reversal = (
                KnowledgeIdentityRevision.all_objects.select_for_update()
                .filter(
                    organization_id=context.organization_id,
                    id=reversal_uuid,
                    object_type=object_type,
                    event_type=KnowledgeIdentityRevision.EventType.MERGED,
                )
                .first()
            )
            if reversal is None:
                raise KnowledgeNotFound("merge lineage to reverse not found")
            if KnowledgeIdentityRevision.all_objects.filter(
                organization_id=context.organization_id, reversal_of=reversal
            ).exists():
                raise KnowledgeServiceError("merge lineage was already reversed")
            expected_before = [_subject_payload(row) for row in reversal.after_subjects]
            expected_after = [_subject_payload(row) for row in reversal.before_subjects]
            if {_subject_key(row) for row in before} != {
                _subject_key(row) for row in expected_before
            } or {_subject_key(row) for row in after} != {
                _subject_key(row) for row in expected_after
            }:
                raise KnowledgeServiceError(
                    "split must exactly reverse the named merge"
                )

        subjects = {_subject_key(row): row for row in [*before, *after]}
        canonical_ids = [row["canonical_id"] for row in subjects.values()]
        locked = list(
            KnowledgeIdentityProjection.all_objects.select_for_update()
            .filter(
                organization_id=context.organization_id,
                object_type=object_type,
                canonical_id__in=canonical_ids,
            )
            .order_by("id")
        )
        projections = {_subject_key(_identity_subject(row)): row for row in locked}
        if set(projections) != set(subjects):
            raise KnowledgeNotFound("identity projection not found")

        if decision_type == "merge":
            if any(
                projections[_subject_key(row)].status
                != KnowledgeIdentityProjection.Status.ACTIVE
                or projections[_subject_key(row)].merged_into_id is not None
                or not projections[_subject_key(row)].current_revision_id
                for row in before
            ):
                raise KnowledgeServiceError("identity merge selection is stale")
            target = projections[_subject_key(after[0])]
            event_type = KnowledgeIdentityRevision.EventType.MERGED
        else:
            assert reversal is not None
            target = projections[_subject_key(before[0])]
            if target.status != KnowledgeIdentityProjection.Status.ACTIVE:
                raise KnowledgeServiceError("identity merge target is stale")
            for subject in after:
                projection = projections[_subject_key(subject)]
                if projection.current_revision_id != reversal.id:
                    raise KnowledgeServiceError("identity merge revision is stale")
                if projection.id == target.id:
                    if projection.merged_into_id is not None:
                        raise KnowledgeServiceError("identity merge target is invalid")
                elif (
                    projection.status != KnowledgeIdentityProjection.Status.MERGED
                    or projection.merged_into_id != target.id
                ):
                    raise KnowledgeServiceError("identity merge lineage is stale")
            event_type = KnowledgeIdentityRevision.EventType.REVERSED

        event = KnowledgeIdentityRevision.all_objects.create(
            organization_id=context.organization_id,
            event_type=event_type,
            object_type=object_type,
            before_subjects=before,
            after_subjects=after,
            decision_authority=authority,
            decision_receipt_ref=receipt_ref,
            evidence_refs=evidence_refs,
            effective_at=effective_at,
            reversal_of=reversal,
            resolver=normalized_resolver,
            request_hash=request_hash,
            idempotency_key=idempotency_key,
        )
        if decision_type == "merge":
            for subject in before:
                projection = projections[_subject_key(subject)]
                projection.status = (
                    KnowledgeIdentityProjection.Status.ACTIVE
                    if projection.id == target.id
                    else KnowledgeIdentityProjection.Status.MERGED
                )
                projection.merged_into = None if projection.id == target.id else target
                projection.current_revision_id = event.id
                projection.save(
                    update_fields=[
                        "status",
                        "merged_into",
                        "current_revision_id",
                        "updated_at",
                    ]
                )
        else:
            for subject in after:
                projection = projections[_subject_key(subject)]
                projection.status = KnowledgeIdentityProjection.Status.ACTIVE
                projection.merged_into = None
                projection.current_revision_id = event.id
                projection.save(
                    update_fields=[
                        "status",
                        "merged_into",
                        "current_revision_id",
                        "updated_at",
                    ]
                )
        result = {
            "disposition": "merged" if decision_type == "merge" else "split",
            "resolver": normalized_resolver,
            "candidates": [],
            "identity_revision_id": str(event.id),
            "lineage": [_identity_lineage(event)],
            "reversible": True,
        }
        metadata = {"identity_idempotency_key": idempotency_key}
        if review_reason:
            metadata["review_reason"] = review_reason
        if decision.get("_review_receipt_id"):
            metadata["review_receipt_id"] = str(decision["_review_receipt_id"])
        if decision.get("_operator_request_hash"):
            metadata["operator_request_hash"] = str(decision["_operator_request_hash"])
        row = _record_result(
            context,
            operation=operation,
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=len(projections),
            metadata=metadata,
        )
    return _with_receipt(result, row)


def _normalized_expected_revisions(value: Mapping[str, Any]) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise KnowledgeServiceError("expected_revision_ids must be an object")
    result: dict[str, str] = {}
    for identity_id, revision_id in value.items():
        try:
            result[str(uuid.UUID(str(identity_id)))] = str(uuid.UUID(str(revision_id)))
        except (TypeError, ValueError) as exc:
            raise KnowledgeServiceError(
                "expected identity revision is invalid"
            ) from exc
    return result


def decide_identity_review(
    context: KnowledgeRequestContext,
    *,
    review_receipt_id: str | uuid.UUID,
    selected_identity_ids: Sequence[str | uuid.UUID],
    selected_evidence_ids: Sequence[str | uuid.UUID],
    expected_revision_ids: Mapping[str, str],
    decision_type: str,
    reason: str,
    actor_id: str,
    idempotency_key: str,
    reversal_of_identity_revision_id: str | uuid.UUID = "",
) -> dict[str, Any]:
    """Apply an operator decision using only server-reloaded review state."""

    _validate_context(context, write=True)
    actor_id = _normalize(actor_id, "actor_id", max_length=255)
    if actor_id != context.actor_id:
        raise KnowledgeServiceError("identity review actor mismatch")
    decision_type = str(decision_type or "").strip()
    if decision_type not in {"merge", "split"}:
        raise KnowledgeServiceError("identity decision must be merge or split")
    reason = _normalize(reason, "reason", max_length=255)
    idempotency_key = _normalize(idempotency_key, "idempotency_key", max_length=255)
    try:
        review_uuid = uuid.UUID(str(review_receipt_id))
        identity_ids = [uuid.UUID(str(value)) for value in selected_identity_ids]
        evidence_ids = [uuid.UUID(str(value)) for value in selected_evidence_ids]
    except (TypeError, ValueError) as exc:
        raise KnowledgeServiceError("identity review selection is invalid") from exc
    if len(identity_ids) != len(set(identity_ids)) or not identity_ids:
        raise KnowledgeServiceError("identity review selection must be unique")
    if len(evidence_ids) != len(set(evidence_ids)) or not evidence_ids:
        raise KnowledgeServiceError("identity review evidence must be unique")
    expected = _normalized_expected_revisions(expected_revision_ids)
    if set(expected) != {str(value) for value in identity_ids}:
        raise KnowledgeServiceError(
            "expected revisions must cover the identity selection"
        )
    reversal_id = str(reversal_of_identity_revision_id or "").strip()
    operator_request_hash = _request_hash(
        "operator_identity_review",
        str(review_uuid),
        [str(value) for value in identity_ids],
        [str(value) for value in evidence_ids],
        expected,
        decision_type,
        reason,
        actor_id,
        idempotency_key,
        reversal_id,
    )
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        prior = (
            KnowledgeAccessReceipt.all_objects.filter(
                organization_id=context.organization_id,
                operation=f"{decision_type}_identity",
                metadata__identity_idempotency_key=idempotency_key,
            )
            .order_by("created_at", "id")
            .first()
        )
        if prior is not None:
            if prior.metadata.get("operator_request_hash") != operator_request_hash:
                raise KnowledgeIdempotencyConflict("identity review mismatch")
            if not isinstance(prior.result_payload, Mapping):
                raise KnowledgeIdempotencyConflict(
                    "identity review replay is unavailable"
                )
            return _with_receipt(dict(prior.result_payload), prior)

        review = KnowledgeAccessReceipt.all_objects.filter(
            organization_id=context.organization_id,
            id=review_uuid,
            status=KnowledgeAccessReceipt.Status.SUCCEEDED,
        ).first()
        if review is None or not isinstance(review.result_payload, Mapping):
            raise KnowledgeNotFound("identity review receipt not found")
        if review.result_hash and review.result_hash != _sha256(review.result_payload):
            raise KnowledgeIdempotencyConflict("identity review receipt is invalid")

        reversal = None
        if decision_type == "merge":
            if review.operation != "resolve_identity":
                raise KnowledgeServiceError(
                    "merge requires an identity resolution review"
                )
            allowed_subjects = [
                _subject_payload(candidate["subject"])
                for candidate in review.result_payload.get("candidates", [])
                if isinstance(candidate, Mapping)
                and isinstance(candidate.get("subject"), Mapping)
            ]
            allowed_evidence = {
                str(ref.get("evidence_id"))
                for candidate in review.result_payload.get("candidates", [])
                if isinstance(candidate, Mapping)
                for ref in candidate.get("evidence_refs", [])
                if isinstance(ref, Mapping) and ref.get("evidence_id")
            }
        else:
            try:
                reversal_uuid = uuid.UUID(reversal_id)
            except ValueError as exc:
                raise KnowledgeServiceError(
                    "split requires a valid merge revision"
                ) from exc
            reversal = KnowledgeIdentityRevision.all_objects.filter(
                organization_id=context.organization_id,
                id=reversal_uuid,
                event_type=KnowledgeIdentityRevision.EventType.MERGED,
            ).first()
            if (
                reversal is None
                or review.operation != "merge_identity"
                or review.result_payload.get("identity_revision_id") != str(reversal.id)
            ):
                raise KnowledgeServiceError(
                    "split review does not match the named merge"
                )
            allowed_subjects = [
                _subject_payload(row) for row in reversal.before_subjects
            ]
            allowed_evidence = {
                str(ref.get("evidence_id"))
                for ref in reversal.evidence_refs
                if isinstance(ref, Mapping) and ref.get("evidence_id")
            }

        allowed_by_key = {
            _subject_key(subject): subject for subject in allowed_subjects
        }
        selected = list(
            KnowledgeIdentityProjection.all_objects.select_for_update()
            .filter(
                organization_id=context.organization_id,
                id__in=identity_ids,
            )
            .order_by("id")
        )
        selected_by_id = {row.id: row for row in selected}
        if set(selected_by_id) != set(identity_ids):
            raise KnowledgeNotFound("identity review selection not found")
        ordered = [selected_by_id[value] for value in identity_ids]
        if any(
            _subject_key(_identity_subject(row)) not in allowed_by_key
            for row in ordered
        ):
            raise KnowledgeServiceError(
                "identity selection was not authorized by the review"
            )
        if any(
            str(row.current_revision_id) != expected[str(row.id)] for row in ordered
        ):
            raise KnowledgeServiceError("identity review is stale")
        if {str(value) for value in evidence_ids} - allowed_evidence:
            raise KnowledgeServiceError(
                "identity evidence was not authorized by the review"
            )
        evidence_rows = {
            row.id: row
            for row in KnowledgeEvidence.all_objects.filter(
                organization_id=context.organization_id,
                id__in=evidence_ids,
            )
        }
        if set(evidence_rows) != set(evidence_ids):
            raise KnowledgeNotFound("identity evidence not found")
        evidence_refs = [
            {
                "evidence_id": str(evidence_rows[value].id),
                "source_type": evidence_rows[value].source_type,
                "source_ref": evidence_rows[value].source_ref,
                "observed_at": evidence_rows[value].observed_at.isoformat(),
            }
            for value in evidence_ids
        ]
        if decision_type == "merge":
            before = [_identity_subject(row) for row in ordered]
            after = [before[0]]
            resolver = dict(review.result_payload.get("resolver") or {})
        else:
            assert reversal is not None
            if {_subject_key(_identity_subject(row)) for row in ordered} != {
                _subject_key(row) for row in allowed_subjects
            }:
                raise KnowledgeServiceError(
                    "split selection must cover the named merge"
                )
            before = [_subject_payload(row) for row in reversal.after_subjects]
            after = [_subject_payload(row) for row in reversal.before_subjects]
            resolver = dict(reversal.resolver)
        authority = {
            "authority_type": "human",
            "authority_key": "organization_admin",
            "authority_ref": f"actor:{actor_id}",
        }
        return revise_identity_projection(
            context,
            object_type=before[0]["object_type"],
            resolver=resolver,
            decision={
                "decision_type": decision_type,
                "before_subjects": before,
                "after_subjects": after,
                "decision_authority": authority,
                "decision_receipt_ref": str(review.id),
                "human_review_receipt_ref": str(review.id),
                "evidence_refs": evidence_refs,
                "effective_at": timezone.now(),
                "reversible": True,
                "reversal_of_identity_revision_id": reversal_id,
                "_review_reason": reason,
                "_review_receipt_id": str(review.id),
                "_operator_request_hash": operator_request_hash,
            },
            idempotency_key=idempotency_key,
        )


from .lifecycle import _existing_replay, _record_result, _with_receipt  # noqa: E402

__all__ = [
    "decide_identity_review",
    "publish_access_policy",
    "resolve_order_anchor_from_crm_deal",
    "resolve_identity_projection",
    "revise_identity_projection",
]
