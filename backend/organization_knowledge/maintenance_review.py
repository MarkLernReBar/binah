"""Admin review of the Nightly maintenance proposals.

``list_open_maintenance_proposals`` shows every proposal that has no decision
row, naming the page it is about. ``decide_open_maintenance_proposal`` answers
one through the capability door (``organization_knowledge.maintenance_decision``
``write``). A ``retire`` accept first performs the governed retraction
(``retract_accepted``) and hands its receipt to the decision, because the
decision records only an effect that already happened. ``refresh`` and ``merge``
proposals can be kept or deferred here; their accept needs a replacement
revision or merge target that this surface does not author.
"""

from __future__ import annotations

import uuid
from typing import Any

from command_center.capabilities import capability_invoke
from task_outbox.contracts import CallContext, UserPrincipal
from tenancy.connection_manager import current_tenant_db_alias

from .lifecycle import retract_accepted
from .models import (
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRevision,
    KnowledgeMaintenanceDecision,
    KnowledgeMaintenanceProposal,
)
from .open_loops import _maintenance_item_ref
from .services import KnowledgeNotFound, KnowledgeRequestContext, KnowledgeServiceError

DECISION_KEY = "organization_knowledge.maintenance_decision.write"
LIST_CAP = 200
ACCEPTABLE_KINDS = {KnowledgeMaintenanceProposal.Kind.RETIRE}
NON_REVIEWABLE_OBJECT_TYPES = (
    "integration_outcome",
    "capability_outcome",
    "research_outcome",
    "governed_action_outcome",
)


def _open_proposals(organization_id) -> list[KnowledgeMaintenanceProposal]:
    alias = current_tenant_db_alias()
    decided = set(
        KnowledgeMaintenanceDecision.objects.using(alias)
        .filter(organization_id=organization_id)
        .values_list("proposal_id", flat=True)
    )
    non_reviewable_projections = (
        AcceptedKnowledgeProjection.objects.using(alias)
        .filter(
            organization_id=organization_id,
            object_type__in=NON_REVIEWABLE_OBJECT_TYPES,
        )
        .values("id")
    )
    rows = (
        KnowledgeMaintenanceProposal.objects.using(alias)
        .filter(organization_id=organization_id)
        .exclude(target_projection_id__in=non_reviewable_projections)
        .order_by("run_day", "kind", "id")
    )
    return [row for row in rows if row.id not in decided]


def _revision_title(revision: AcceptedKnowledgeRevision) -> str:
    payload = revision.payload if isinstance(revision.payload, dict) else {}
    return str(payload.get("title") or payload.get("name") or payload.get("text") or "")[:160]


def list_open_maintenance_proposals(context: KnowledgeRequestContext) -> dict[str, Any]:
    alias = current_tenant_db_alias()
    proposals = _open_proposals(context.organization_id)
    revisions = {
        row.id: row
        for row in AcceptedKnowledgeRevision.objects.using(alias)
        .select_related("projection")
        .filter(
            organization_id=context.organization_id,
            id__in=[row.target_revision_id for row in proposals[:LIST_CAP]],
        )
    }
    items = []
    for row in proposals[:LIST_CAP]:
        revision = revisions.get(row.target_revision_id)
        items.append(
            {
                "item_ref": _maintenance_item_ref(
                    kind=row.kind, run_day=row.run_day, target_key=row.target_key
                ),
                "kind": row.kind,
                "rationale": row.rationale,
                "title": _revision_title(revision) if revision else "",
                "subject": revision.projection.subject_ref if revision else "",
                "object_type": revision.projection.object_type if revision else "",
                "proposed_at": row.created_at.isoformat(),
                "can_accept": row.kind in ACCEPTABLE_KINDS,
            }
        )
    return {"total": len(proposals), "items": items, "truncated": len(proposals) > LIST_CAP}


def _proposal_for_ref(organization_id, item_ref: str) -> KnowledgeMaintenanceProposal:
    for row in _open_proposals(organization_id):
        if (
            _maintenance_item_ref(kind=row.kind, run_day=row.run_day, target_key=row.target_key)
            == item_ref
        ):
            return row
    raise KnowledgeNotFound("maintenance proposal not found or already decided")


def decide_open_maintenance_proposal(
    context: KnowledgeRequestContext,
    *,
    organization,
    user,
    item_ref: str,
    decision: str,
    reason: str,
) -> dict[str, Any]:
    from users.command_center_service import resolve_active_membership_admin_authority

    if resolve_active_membership_admin_authority(organization=organization, actor=user) is None:
        raise KnowledgeServiceError("current organization-admin membership is required")
    if decision not in {"accept", "reject"}:
        raise KnowledgeServiceError("decision must be accept or reject")
    reason = str(reason or "").strip()
    if not reason:
        raise KnowledgeServiceError("a reason is required")
    proposal = _proposal_for_ref(context.organization_id, item_ref)
    payload: dict[str, Any] = {"item_ref": item_ref, "decision": decision, "reason": reason[:1000]}
    if decision == "accept":
        if proposal.kind not in ACCEPTABLE_KINDS:
            raise KnowledgeServiceError(
                f"a {proposal.kind} proposal needs a replacement revision first; "
                "keep it for now"
            )
        revision = AcceptedKnowledgeRevision.objects.using(current_tenant_db_alias()).get(
            organization_id=context.organization_id, id=proposal.target_revision_id
        )
        retraction = retract_accepted(
            context,
            projection_id=proposal.target_projection_id,
            reason=reason[:255],
            authority_key=revision.authority_key,
            authority_receipt_ref=f"maintenance-proposal:{item_ref}",
            idempotency_key=f"maintenance-retract:{item_ref}",
            expected_current_revision_id=proposal.target_revision_id,
        )
        payload["action_receipt_id"] = retraction["receipt"]["receipt_id"]
    outcome = capability_invoke(
        CallContext(org_id=organization.id, principal=UserPrincipal(subject=str(user.pk))),
        DECISION_KEY,
        payload,
        idempotency_key=f"maintenance-decision:{item_ref}:{decision}:{uuid.uuid4()}",
    )
    return {"item_ref": item_ref, "decision": decision, "result": dict(outcome.result)}
