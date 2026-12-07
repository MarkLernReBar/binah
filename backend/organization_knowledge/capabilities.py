"""Capability handlers owned by Organization Knowledge."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import Any, Mapping

from command_center.capabilities import (
    CapabilityInvocationContext,
    register_capability_handler,
)
from users.command_center_service import resolve_active_membership_admin_authority

from .access_grants import effective_access_grants
from .services import KnowledgeAuthorizationError, KnowledgeRequestContext


class MaintenanceDecisionWriteHandler:
    """Translate the trusted capability actor into a fresh knowledge authority."""

    def invoke(
        self,
        context: CapabilityInvocationContext,
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        actor = context.actor
        authority = resolve_active_membership_admin_authority(
            organization=context.organization,
            actor=actor,
        )
        if authority is None:
            raise KnowledgeAuthorizationError(
                "current organization-admin membership is required"
            )
        idempotency_key = str(payload.get("idempotency_key") or "").strip()
        if not idempotency_key:
            raise KnowledgeAuthorizationError(
                "maintenance decisions require an idempotency key"
            )
        request_binding = hashlib.sha256(
            (
                f"{context.organization.id}:{authority.user_id}:"
                f"{idempotency_key}"
            ).encode("utf-8")
        ).hexdigest()
        knowledge_context = KnowledgeRequestContext.from_capability_invocation(
            invocation_context=context,
            purpose="Decide an Organization Knowledge maintenance proposal.",
            request_id=f"maintenance-decision:{request_binding}",
        )
        knowledge_context = replace(
            knowledge_context,
            actor_id=authority.user_id,
            access_grants=effective_access_grants(
                organization=context.organization,
                actor=actor,
            ),
        )

        from .open_loops import decide_maintenance_proposal

        return decide_maintenance_proposal(
            knowledge_context,
            item_ref=str(payload.get("item_ref") or ""),
            decision=str(payload.get("decision") or ""),
            reason=str(payload.get("reason") or ""),
            action_receipt_id=payload.get("action_receipt_id"),
        )


class BrainNoteWriteHandler:
    """File one remembered note as a proposed Brain page. It never publishes."""

    def invoke(
        self,
        context: CapabilityInvocationContext,
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        import uuid

        from django.utils import timezone

        from .brain_notes import propose_shared_page

        title = str(payload.get("title") or "").strip()
        text = str(payload.get("text") or "").strip()
        if not title or not text:
            raise KnowledgeAuthorizationError("a note needs a title and text")
        actor = context.actor
        owner = f"user:{actor.pk}"
        knowledge_context = KnowledgeRequestContext.from_capability_invocation(
            invocation_context=context,
            purpose="Propose a remembered note for the Company Brain.",
            request_id=f"brain-note:{context.organization.id}:{actor.pk}:{uuid.uuid4()}",
        )
        knowledge_context = replace(
            knowledge_context,
            access_grants=effective_access_grants(
                organization=context.organization,
                actor=actor,
            ),
        )
        source_note = str(payload.get("source_note") or "").strip()
        source_ref = f"aria-chat:{owner}:{timezone.now().date().isoformat()}"
        if source_note:
            source_ref = f"{source_ref}:{source_note}"[:480]
        return propose_shared_page(
            knowledge_context,
            owner=owner,
            title=title,
            text=text,
            category=str(payload.get("category") or ""),
            source_ref=source_ref,
        )


def register_organization_knowledge_capabilities() -> None:
    register_capability_handler(
        "organization_knowledge",
        "maintenance_decision",
        "write",
        MaintenanceDecisionWriteHandler(),
        persistent=True,
    )
    register_capability_handler(
        "organization_knowledge",
        "brain_note",
        "write",
        BrainNoteWriteHandler(),
        persistent=True,
    )


__all__ = [
    "MaintenanceDecisionWriteHandler",
    "register_organization_knowledge_capabilities",
]
