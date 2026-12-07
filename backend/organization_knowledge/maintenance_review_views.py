"""HTTP surface for the Nightly maintenance review list. Administrators only."""

from __future__ import annotations

import uuid
from typing import Mapping

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from users.permissions import IsOrganizationAdmin

from .access_grants import effective_access_grants
from .maintenance_review import decide_open_maintenance_proposal, list_open_maintenance_proposals
from .services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeAuthorizationError,
    KnowledgeIdempotencyConflict,
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
)


def _organization(request):
    return getattr(getattr(request.user, "profile", None), "organization", None)


def _context(request, *, write: bool) -> KnowledgeRequestContext:
    organization = _organization(request)
    return KnowledgeRequestContext._build(
        organization=organization,
        actor_id=str(request.user.pk),
        permission_scope=(WRITE_PERMISSION if write else READ_PERMISSION,),
        purpose="Review Nightly maintenance proposals.",
        request_id=f"maintenance-review:{uuid.uuid4()}",
        access_grants=effective_access_grants(organization=organization, actor=request.user),
    )


def _refusal(error: Exception) -> Response:
    code = status.HTTP_400_BAD_REQUEST
    if isinstance(error, KnowledgeNotFound):
        code = status.HTTP_404_NOT_FOUND
    elif isinstance(error, KnowledgeAuthorizationError):
        code = status.HTTP_403_FORBIDDEN
    elif isinstance(error, KnowledgeIdempotencyConflict):
        code = status.HTTP_409_CONFLICT
    return Response({"detail": str(error)}, status=code)


class KnowledgeMaintenanceProposalListView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def get(self, request):
        if _organization(request) is None:
            return Response({"detail": "Organization access is required."}, status=403)
        try:
            return Response(list_open_maintenance_proposals(_context(request, write=False)))
        except KnowledgeServiceError as exc:
            return _refusal(exc)


class KnowledgeMaintenanceProposalDecisionView(APIView):
    """``{item_ref, decision: accept|reject, reason}``."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request):
        organization = _organization(request)
        if organization is None:
            return Response({"detail": "Organization access is required."}, status=403)
        data = request.data if isinstance(request.data, Mapping) else {}
        try:
            return Response(
                decide_open_maintenance_proposal(
                    _context(request, write=True),
                    organization=organization,
                    user=request.user,
                    item_ref=str(data.get("item_ref") or ""),
                    decision=str(data.get("decision") or ""),
                    reason=str(data.get("reason") or ""),
                )
            )
        except KnowledgeServiceError as exc:
            return _refusal(exc)
