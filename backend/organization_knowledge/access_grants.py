"""Membership-bound access grants for human Organization Knowledge reads."""

from __future__ import annotations

import time
import uuid
from collections import defaultdict
from typing import Any, Mapping, Sequence

from django.db import transaction

from tenancy.connection_manager import current_tenant_db_alias
from users.command_center_service import resolve_active_membership_authority

from .lifecycle import _existing_replay, _record_result
from .models import (
    KnowledgeAccessGrantAssignment,
    KnowledgeAccessPolicy,
    KnowledgeAccessReceipt,
)
from .services import (
    KnowledgeIdempotencyConflict,
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _bound_tenant_read,
    _normalize,
    _request_hash,
    _sha256,
    _validate_context,
)


class KnowledgeGrantAssignmentStale(KnowledgeServiceError):
    """The operator decided against an assignment version that is no longer current."""

    def __init__(
        self,
        *,
        expected_version: int,
        current_version: int,
        current_status: str,
    ) -> None:
        super().__init__("access grant changed; reload before deciding")
        self.expected_version = expected_version
        self.current_version = current_version
        self.current_status = current_status


def _human_label(value: str, *, access_suffix: bool = False) -> str:
    tail = str(value or "").strip().replace(":", ".").split(".")[-1]
    label = " ".join(tail.replace("_", "-").split("-")).strip().capitalize()
    if not label:
        label = "Knowledge access"
    if access_suffix and not label.lower().endswith("access"):
        label = f"{label} access"
    return label


def _assignment_result_matches(
    assignment: KnowledgeAccessGrantAssignment,
) -> bool:
    receipt = assignment.latest_receipt
    payload = receipt.result_payload
    if (
        receipt.operation != "decide_access_grant"
        or receipt.status != KnowledgeAccessReceipt.Status.SUCCEEDED
        or not isinstance(payload, Mapping)
        or not receipt.request_hash
        or receipt.result_hash != _sha256(payload)
    ):
        return False
    result = payload.get("assignment")
    if not isinstance(result, Mapping):
        return False
    expected = {
        "assignment_id": str(assignment.id),
        "member_id": str(assignment.membership_id),
        "grant_key": assignment.grant_key,
        "grant_label": _human_label(assignment.grant_key, access_suffix=True),
        "status": assignment.status,
        "version": assignment.version,
    }
    metadata = receipt.metadata
    return result == expected and all(
        (
            str(metadata.get("assignment_id") or "") == str(assignment.id),
            str(metadata.get("member_id") or "") == str(assignment.membership_id),
            str(metadata.get("grant_key") or "") == assignment.grant_key,
            str(metadata.get("new_status") or "") == assignment.status,
            metadata.get("new_version") == assignment.version,
            str(metadata.get("decision") or "")
            == ("grant" if assignment.status == assignment.Status.ACTIVE else "revoke"),
        )
    )


def _effective_grants_for_membership(
    *,
    organization_id: Any,
    membership_id: Any,
) -> tuple[str, ...]:
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        context = KnowledgeRequestContext._build(
            organization=organization_id,
            actor_id="system:access-grant-resolution",
            permission_scope=("organization_knowledge:read",),
            purpose="Resolve current member knowledge grants.",
            request_id=f"access-grant-resolution:{uuid.uuid4()}",
        )
        _bind_database_scope(context, using=knowledge_alias)
        assignments = list(
            KnowledgeAccessGrantAssignment.all_objects.filter(
                organization_id=organization_id,
                membership_id=membership_id,
                status=KnowledgeAccessGrantAssignment.Status.ACTIVE,
            ).select_related("latest_receipt")
        )
    return tuple(
        sorted(
            assignment.grant_key
            for assignment in assignments
            if _assignment_result_matches(assignment)
        )
    )


def effective_access_grants(
    *,
    organization: Any,
    actor: Any,
    explicit_system_grants: Sequence[str] = (),
) -> tuple[str, ...]:
    """Resolve humans from Membership; preserve grants on trusted non-human contexts."""

    if bool(getattr(actor, "is_authenticated", False)):
        authority = resolve_active_membership_authority(
            organization=organization,
            actor=actor,
        )
        if authority is None:
            return ()
        # BOUND TENANT (routed-access-binds slice 8): the assignment read below
        # is the measured 83-event routed-access site, and this entry is
        # reached from request and worker legs alike. The publication wraps the
        # whole resolution so the alias resolves INSIDE the token (a dedicated
        # binding redirects it) and the roster resolve runs BEFORE the helper's
        # transaction opens. The helper body stays byte-identical to its
        # pre-slice shape: its ``all_objects`` read carries the package's
        # explicit ``organization_id`` predicate convention, and re-indenting
        # it into a wrap would newly author that line under the
        # unscoped-tenant-query ratchet. See ``services._bound_tenant_read``
        # for the measured finding and the idiom.
        #
        # ROUND-3 ENTRY-PATH EVIDENCE (coordinator security review, third
        # round, 2026-11-08; this entry has no ``_validate_context`` leg, so
        # the lifecycle adjudication's context-validation leg does not apply
        # -- this is the access-grants-specific replacement). No caller
        # arrives token-bound for a different organization than
        # ``authority.organization_id``: the resolver CONSTRUCTS the authority
        # from the organization the caller passed
        # (``users/command_center_service.resolve_active_membership_authority``
        # keys ``find_unique_active_membership(organization_id=organization.id,
        # ...)`` and answers ``membership.organization_id`` -- the lookup
        # cannot return another organization's membership), and every caller's
        # organization derives from the same source the token publisher used:
        # the request-resolved organization under the request middleware
        # (brain_note_views, brain_views, maintenance_review_views,
        # views._request_context, capabilities, platform_service_handlers,
        # open_loops, lifecycle.correct_accepted), the Aria run's organization
        # on the AG-UI legs (aria_memory_mounts, context_service,
        # motion_brief_context, page_envelope, signal_providers,
        # aria_copilot_intent_routing -- ``_execute_impl`` resolves the run's
        # grants once at ``platform_chat_service.py:7176``), or no token at
        # all (``measure_brain_reads``, local-only, allowlisted, takes the
        # resolve leg). The AG-UI legs run inside the streamed body where the
        # middleware re-publishes the token and no live bind exists, so the
        # round-2 in-boundary sketch would falsely refuse them for a
        # dedicated tenant -- the false-refusal evidence covers this entry
        # too. The token-layer closure stays the recorded cross-surface
        # follow-up folded through slice-6.
        with _bound_tenant_read(authority.organization_id):
            return _effective_grants_for_membership(
                organization_id=authority.organization_id,
                membership_id=authority.membership_id,
            )
    return tuple(
        sorted({str(value).strip() for value in explicit_system_grants if str(value).strip()})
    )


def access_grant_catalog(
    context: KnowledgeRequestContext,
    *,
    assigned_grants: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Return the small, policy-authored set of grants an administrator may choose."""

    _validate_context(context, write=False)
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        policies = list(
            KnowledgeAccessPolicy.all_objects.filter(
                organization_id=context.organization_id,
            ).order_by("policy_ref", "-version", "-id")
        )
    latest_by_ref: dict[str, KnowledgeAccessPolicy] = {}
    for policy in policies:
        latest_by_ref.setdefault(policy.policy_ref, policy)
    by_grant: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for policy in latest_by_ref.values():
        for grant_key in policy.required_grants:
            normalized = str(grant_key or "").strip()
            if not normalized:
                continue
            by_grant[normalized].append(
                {
                    "policy_ref": policy.policy_ref,
                    "label": _human_label(policy.policy_ref),
                    "version": policy.version,
                }
            )
    catalog = [
        {
            "grant_key": grant_key,
            "label": _human_label(grant_key, access_suffix=True),
            "assignable": True,
            "policy_refs": sorted(
                policies,
                key=lambda row: (row["label"], row["policy_ref"], row["version"]),
            ),
        }
        for grant_key, policies in sorted(by_grant.items())
    ]
    current_keys = set(by_grant)
    for assignment in assigned_grants:
        grant_key = str(assignment.get("grant_key") or "").strip()
        if not grant_key or grant_key in current_keys:
            continue
        catalog.append(
            {
                "grant_key": grant_key,
                "label": str(assignment.get("grant_label") or "").strip()
                or _human_label(grant_key, access_suffix=True),
                "assignable": False,
                "policy_refs": [],
            }
        )
    return sorted(catalog, key=lambda row: (row["label"], row["grant_key"]))


def member_grant_assignments(
    context: KnowledgeRequestContext,
    *,
    membership_id: Any,
) -> list[dict[str, Any]]:
    _validate_context(context, write=False)
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        rows = list(
            KnowledgeAccessGrantAssignment.all_objects.filter(
                organization_id=context.organization_id,
                membership_id=membership_id,
            )
            .select_related("latest_receipt")
            .order_by("grant_key", "id")
        )
    assignments = []
    for assignment in rows:
        if not _assignment_result_matches(assignment):
            continue
        metadata = assignment.latest_receipt.metadata
        assignments.append(
            {
                "grant_key": assignment.grant_key,
                "grant_label": _human_label(assignment.grant_key, access_suffix=True),
                "status": assignment.status,
                "version": assignment.version,
                "last_decision": {
                    "decision": str(metadata.get("decision") or ""),
                    "reason": str(metadata.get("reason") or ""),
                    "decided_at": assignment.latest_receipt.created_at.isoformat(),
                    "receipt_id": str(assignment.latest_receipt_id),
                },
            }
        )
    return assignments


def _assignment_payload(
    *,
    assignment_id: uuid.UUID,
    membership_id: uuid.UUID,
    grant_key: str,
    status: str,
    version: int,
) -> dict[str, Any]:
    return {
        "assignment_id": str(assignment_id),
        "member_id": str(membership_id),
        "grant_key": grant_key,
        "grant_label": _human_label(grant_key, access_suffix=True),
        "status": status,
        "version": version,
    }


def _decision_response(
    result: Mapping[str, Any],
    receipt: KnowledgeAccessReceipt,
) -> dict[str, Any]:
    return {
        **dict(result),
        "receipt": {
            "receipt_id": str(receipt.id),
            "request_id": receipt.request_id,
            "operation": receipt.operation,
            "status": receipt.status,
            "created_at": receipt.created_at.isoformat(),
        },
    }


def decide_access_grant(
    context: KnowledgeRequestContext,
    *,
    membership_id: str | uuid.UUID,
    grant_key: str,
    decision: str,
    expected_version: int,
    reason: str,
) -> dict[str, Any]:
    """Atomically grant, revoke, or re-grant one declared policy grant."""

    _validate_context(context, write=True)
    try:
        member_uuid = uuid.UUID(str(membership_id))
    except (TypeError, ValueError) as exc:
        raise KnowledgeNotFound("active organization member not found") from exc
    normalized_grant = _normalize(grant_key, "grant_key", max_length=255)
    normalized_decision = str(decision or "").strip().lower()
    if normalized_decision not in {"grant", "revoke"}:
        raise KnowledgeServiceError("decision must be grant or revoke")
    if (
        isinstance(expected_version, bool)
        or not isinstance(expected_version, int)
        or expected_version < 0
    ):
        raise KnowledgeServiceError("expected_version must be a non-negative integer")
    normalized_reason = _normalize(reason, "reason", max_length=1000)
    request_hash = _request_hash(
        "decide_access_grant",
        str(member_uuid),
        normalized_grant,
        normalized_decision,
        expected_version,
        normalized_reason,
    )
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        # The declared policy row is the existing organization-scoped lock that
        # serializes simultaneous first grants before an assignment row exists.
        policies = list(
            KnowledgeAccessPolicy.all_objects.select_for_update()
            .filter(organization_id=context.organization_id)
            .order_by("policy_ref", "-version", "-id")
        )
        current_policies: dict[str, KnowledgeAccessPolicy] = {}
        for policy in policies:
            current_policies.setdefault(policy.policy_ref, policy)
        grant_is_declared = any(
            normalized_grant in policy.required_grants for policy in current_policies.values()
        )
        replay = _existing_replay(
            context,
            operation="decide_access_grant",
            request_hash=request_hash,
        )
        if replay is not None:
            return _decision_response(*replay)
        if normalized_decision == "grant" and not grant_is_declared:
            raise KnowledgeNotFound("declared knowledge access grant not found")
        assignment = (
            KnowledgeAccessGrantAssignment.all_objects.select_for_update()
            .filter(
                organization_id=context.organization_id,
                membership_id=member_uuid,
                grant_key=normalized_grant,
            )
            .first()
        )
        current_version = assignment.version if assignment is not None else 0
        current_status = assignment.status if assignment is not None else "unassigned"
        if expected_version != current_version:
            raise KnowledgeGrantAssignmentStale(
                expected_version=expected_version,
                current_version=current_version,
                current_status=current_status,
            )
        if normalized_decision == "revoke" and assignment is None:
            raise KnowledgeNotFound("knowledge access grant assignment not found")
        if assignment is not None and (
            (normalized_decision == "grant" and assignment.status == assignment.Status.ACTIVE)
            or (normalized_decision == "revoke" and assignment.status == assignment.Status.REVOKED)
        ):
            raise KnowledgeServiceError(f"knowledge access grant is already {assignment.status}")

        assignment_id = assignment.id if assignment is not None else uuid.uuid4()
        next_status = (
            KnowledgeAccessGrantAssignment.Status.ACTIVE
            if normalized_decision == "grant"
            else KnowledgeAccessGrantAssignment.Status.REVOKED
        )
        next_version = current_version + 1
        result = {
            "assignment": _assignment_payload(
                assignment_id=assignment_id,
                membership_id=member_uuid,
                grant_key=normalized_grant,
                status=next_status,
                version=next_version,
            )
        }
        receipt = _record_result(
            context,
            operation="decide_access_grant",
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=1,
            metadata={
                "assignment_id": str(assignment_id),
                "member_id": str(member_uuid),
                "grant_key": normalized_grant,
                "decision": normalized_decision,
                "reason": normalized_reason,
                "prior_version": current_version,
                "prior_status": current_status,
                "new_version": next_version,
                "new_status": next_status,
            },
        )
        if assignment is None:
            KnowledgeAccessGrantAssignment.all_objects.create(
                id=assignment_id,
                organization_id=context.organization_id,
                membership_id=member_uuid,
                grant_key=normalized_grant,
                status=next_status,
                version=next_version,
                latest_receipt=receipt,
            )
        else:
            assignment.status = next_status
            assignment.version = next_version
            assignment.latest_receipt = receipt
            assignment.save(update_fields=["status", "version", "latest_receipt", "updated_at"])
    return _decision_response(result, receipt)


__all__ = [
    "KnowledgeGrantAssignmentStale",
    "access_grant_catalog",
    "decide_access_grant",
    "effective_access_grants",
    "member_grant_assignments",
]
