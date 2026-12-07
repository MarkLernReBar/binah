"""HTTP surface for adding knowledge: shared notes are proposed, personal notes stay private."""

from __future__ import annotations

import uuid
from typing import Mapping

from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from users.permissions import IsOrganizationMember

from .access_grants import effective_access_grants
from .brain_notes import propose_shared_page, write_personal_note
from .page_provenance import page_provenance
from .services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeAuthorizationError,
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
)

SCOPES = ("shared", "personal")


class KnowledgeNoteSubmitView(APIView):
    """``{title, body, scope: shared|personal, category?}``.

    ``shared`` files a proposal for an administrator to accept in Manage -> Review
    and returns ``status: proposed``. ``personal`` writes to the caller's private
    notepad and returns ``scope: personal``. Neither publishes company knowledge.
    """

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def post(self, request):
        organization = getattr(getattr(request.user, "profile", None), "organization", None)
        if organization is None:
            return Response({"detail": "Organization access is required."}, status=403)
        data = request.data if isinstance(request.data, Mapping) else {}
        scope = str(data.get("scope") or "shared")
        title = str(data.get("title") or "")
        body = str(data.get("body") or "")
        category = str(data.get("category") or "")
        try:
            if scope not in SCOPES:
                raise KnowledgeServiceError("scope must be shared or personal")
            if scope == "personal":
                return Response(
                    write_personal_note(
                        organization=organization,
                        user=request.user,
                        title=title,
                        text=body,
                        category=category,
                    ),
                    status=status.HTTP_201_CREATED,
                )
            owner = f"user:{request.user.pk}"
            context = KnowledgeRequestContext._build(
                organization=organization,
                actor_id=owner,
                permission_scope=(WRITE_PERMISSION,),
                purpose="Propose a note added from the Company Brain editor.",
                request_id=f"add-knowledge:{uuid.uuid4()}",
                access_grants=effective_access_grants(
                    organization=organization, actor=request.user
                ),
            )
            result = propose_shared_page(
                context,
                owner=owner,
                title=title,
                text=body,
                category=category,
                source_ref=f"add-knowledge:{owner}:{timezone.now().date().isoformat()}",
                prefix="page",
            )
            return Response({**result, "scope": "shared"}, status=status.HTTP_201_CREATED)
        except KnowledgeNotFound as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except KnowledgeAuthorizationError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except KnowledgeServiceError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class KnowledgePageProvenanceView(APIView):
    """``?page_key=`` -> ``{owner, saved_at, source}`` for an authored or native Brain page."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request):
        organization = getattr(getattr(request.user, "profile", None), "organization", None)
        if organization is None:
            return Response({"detail": "Organization access is required."}, status=403)
        context = KnowledgeRequestContext._build(
            organization=organization,
            actor_id=f"user:{request.user.pk}",
            permission_scope=(READ_PERMISSION,),
            purpose="Show who owns a page and where it came from.",
            request_id=f"page-provenance:{uuid.uuid4()}",
            access_grants=effective_access_grants(organization=organization, actor=request.user),
        )
        try:
            return Response(page_provenance(context, str(request.query_params.get("page_key") or "")))
        except KnowledgeNotFound as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
