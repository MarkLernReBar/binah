"""Authenticated administrator API for connected sources.

Authority is the live workspace administrator, not a claim about one: every route
declares :class:`IsOrganizationAdmin` and then re-checks the ACTIVE membership
row (``resolve_active_membership_admin_authority``), which is the same bar the
Organization Knowledge decision routes apply. A viewer or a plain member is
refused, because a connection holds a credential and decides what enters the
workspace's review queue.

CSRF is enforced by DRF's ``SessionAuthentication`` for every unsafe method: these
routes accept a browser session and nothing else, so a cross-site POST cannot
change a source's credential or turn one on.

The nightly switch this page reads is the DOMAIN's route
(``organization_knowledge.brain_views.BrainDreamingSettingsView`` mounted from
``organization_knowledge.brain_urls``), not a second copy here: one switch, one
implementation, and the same flag both nightly families read.

The synchronous sync route runs with NO model budget. A manual press must answer
inside an HTTP request, and one workspace-model completion per item would not; the
scheduled pull is where model-assisted classification runs, and the connection's
``model_state`` says so (``not_requested``/``budget``) instead of leaving the
operator to guess whether the model was used.

Failure mapping is fixed and lives in :func:`_refusal`:

===========================  =====================================================
404                          no such source in this workspace
409                          the source conflicts with an existing one, is turned
                             off, or moved under this run (retry), or its
                             credential must be re-entered
400                          the request body or locator is not acceptable
503                          the provider adapters or the tenant scope are
                             unavailable
===========================  =====================================================
"""

from __future__ import annotations

import uuid
from typing import Any, Mapping

from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from organization_knowledge.access_grants import effective_access_grants
from organization_knowledge.services import KnowledgeRequestContext, WRITE_PERMISSION
from users.command_center_service import resolve_active_membership_admin_authority
from users.permissions import IsOrganizationAdmin, effective_request_organization

from . import model_assist, services, sync
from .errors import (
    SourceConflict,
    SourceCredentialError,
    SourceDisabled,
    SourceError,
    SourceNotFound,
    SourceProviderUnavailable,
    SourceScopeError,
    SourceStateChanged,
    SourceValidationError,
)

#: Body keys the create route accepts, and nothing else.
_CREATE_FIELDS = frozenset(
    {"provider", "locator", "label", "token", "share_with_workspace", "model_assisted"}
)
#: Body keys the update route accepts; exactly one of them per request.
_UPDATE_FIELDS = frozenset({"enabled", "token", "model_assisted"})


def _require_admin(request) -> Any:
    """The request's organization, after proving a live administrator membership."""

    organization = effective_request_organization(request)
    if organization is None:
        raise PermissionDenied("You must be a member of an organization to perform this action.")
    if (
        resolve_active_membership_admin_authority(
            organization=organization, actor=request.user
        )
        is None
    ):
        raise PermissionDenied(
            "Active organization administrator membership is required."
        )
    return organization


def _knowledge_context(request, organization, operation: str) -> KnowledgeRequestContext:
    actor = getattr(request.user, "id", None) or request.user.get_username()
    return KnowledgeRequestContext._build(
        organization=organization,
        actor_id=actor,
        permission_scope=(WRITE_PERMISSION,),
        purpose="Connect an external source to the Company Brain review queue.",
        request_id=f"connected-source:{operation}:{uuid.uuid4()}",
        access_grants=effective_access_grants(
            organization=organization, actor=request.user
        ),
    )


def _refusal(exc: SourceError) -> Response:
    if isinstance(exc, SourceNotFound):
        code = status.HTTP_404_NOT_FOUND
    elif isinstance(exc, (SourceConflict, SourceDisabled, SourceStateChanged, SourceCredentialError)):
        code = status.HTTP_409_CONFLICT
    elif isinstance(exc, SourceProviderUnavailable):
        code = status.HTTP_503_SERVICE_UNAVAILABLE
    elif isinstance(exc, SourceScopeError):
        code = status.HTTP_503_SERVICE_UNAVAILABLE
    else:
        code = status.HTTP_400_BAD_REQUEST
    return Response({"detail": exc.message, "code": exc.code}, status=code)


def _body(request) -> Mapping[str, Any] | None:
    data = request.data
    if data is None:
        return {}
    if not isinstance(data, Mapping):
        return None
    return data


class SourceConnectionListView(APIView):
    """List this workspace's sources, or add one."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def get(self, request):
        organization = _require_admin(request)
        rows = services.list_connections(organization.id)
        return Response(
            {
                "connections": [services.serialize_connection(row) for row in rows],
                # The consent sentence the create form must show next to the
                # model-assisted checkbox: served from the server so the client
                # cannot describe the setting differently from the code that
                # enforces it.
                "model_assist_consent": services.MODEL_ASSIST_CONSENT,
            }
        )

    def post(self, request):
        organization = _require_admin(request)
        body = _body(request)
        if body is None:
            return Response(
                {"detail": "a JSON object body is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        unknown = set(body) - _CREATE_FIELDS
        if unknown:
            return Response(
                {"detail": f"unexpected field(s): {', '.join(sorted(unknown))}"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not str(body.get("provider") or "").strip() or not str(
            body.get("locator") or ""
        ).strip():
            return Response(
                {"detail": "provider and locator are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if body.get("share_with_workspace") is not True:
            return Response(
                {
                    "detail": "sharing this source's material with workspace review "
                    "must be explicitly confirmed",
                    "code": "invalid_source",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        model_assisted = body.get("model_assisted", False)
        if not isinstance(model_assisted, bool):
            return Response(
                {"detail": "model_assisted must be true or false"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            row = services.create_connection(
                organization_id=organization.id,
                provider=body.get("provider"),
                locator=body.get("locator"),
                label=body.get("label") or "",
                token=body.get("token") or "",
                share_with_workspace=True,
                model_assisted=model_assisted,
                created_by=str(getattr(request.user, "id", "")),
            )
        except SourceError as exc:
            return _refusal(exc)
        return Response(services.serialize_connection(row), status=status.HTTP_201_CREATED)


class SourceConnectionDetailView(APIView):
    """Turn a source on or off, or replace its credential."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def patch(self, request, connection_id):
        organization = _require_admin(request)
        body = _body(request)
        if body is None:
            return Response(
                {"detail": "a JSON object body is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        keys = frozenset(body)
        if not keys or not keys <= _UPDATE_FIELDS or len(keys) != 1:
            return Response(
                {"detail": "send exactly one of enabled, token or model_assisted"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            if "enabled" in body:
                row = services.update_connection(
                    organization_id=organization.id,
                    connection_id=connection_id,
                    enabled=body.get("enabled"),
                )
            elif "model_assisted" in body:
                row = services.update_connection(
                    organization_id=organization.id,
                    connection_id=connection_id,
                    model_assisted=body.get("model_assisted"),
                )
            else:
                row = services.update_connection(
                    organization_id=organization.id,
                    connection_id=connection_id,
                    token=body.get("token") or "",
                )
        except SourceError as exc:
            return _refusal(exc)
        return Response(services.serialize_connection(row))


class SourceConnectionSyncView(APIView):
    """Pull one bounded page for a source, synchronously, and report the truth.

    The response is the ``Connection`` the contract names — including
    ``last_status`` and ``last_error`` when the provider failed. A failed pull is
    a reportable outcome, not a 500: the client needs to see ``failed`` and the
    code, exactly as the source's own record now holds it.
    """

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request, connection_id):
        organization = _require_admin(request)
        body = _body(request)
        if body is None:
            return Response(
                {"detail": "a JSON object body is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if body:
            return Response(
                {"detail": "this route takes an empty JSON object"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        context = _knowledge_context(request, organization, "sync")
        try:
            sync.sync_connection(
                context,
                connection_id,
                max_pages=sync.MAX_PAGES_PER_INTERACTIVE_RUN,
                model_budget=model_assist.MAX_MODEL_ITEMS_PER_INTERACTIVE_RUN,
            )
        except SourceError as exc:
            return _refusal(exc)
        row = services.get_connection(organization.id, connection_id)
        if row is None:
            return Response(
                {"detail": "that source does not exist in this workspace"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(services.serialize_connection(row))


__all__ = [
    "SourceConnectionDetailView",
    "SourceConnectionListView",
    "SourceConnectionSyncView",
]
