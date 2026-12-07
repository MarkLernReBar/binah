"""Authenticated HTTP routes for the governed knowledge-input boundary.

SEVEN ROUTES, TWO AUDIENCES. An administrator of the organization declares or
revokes what a client surface may submit and read. A member submits evidence and
reads accepted outputs. The organization is never a request parameter: it comes
from the authenticated session, and the permission classes refuse an actor who
holds no role in it.

ERRORS ARE TYPED, NOT GENERIC. Each refusal carries a stable ``error.code`` so a
client can branch without parsing prose, and the codes separate the three
situations that used to collapse into one 400: a declaration that is not
admissible (``invalid_declaration``), a submission or read that is admissible in
general but outside THIS organization's binding (``outside_binding``), and a
server whose Organization Knowledge wiring is absent (``intake_unavailable``,
HTTP 503 -- a retry after wiring is correct, and nothing was written).
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Mapping

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from organization_knowledge.object_types import UnsupportedObjectType
from users.permissions import IsOrganizationAdmin, IsOrganizationMember

from . import ports
from .bindings import OUTPUT_KINDS, BindingDeclarationError
from .serializers import (
    BindingRevocationSerializer,
    InputBindingDeclarationSerializer,
    OutputBindingDeclarationSerializer,
    OutputReadSerializer,
    SubmissionSerializer,
)
from .service import (
    BindingNotDeclared,
    BindingRevoked,
    InputRequestContext,
    KnowledgeInputsAuthorizationError,
    KnowledgeInputsConflict,
    KnowledgeInputsError,
    KnowledgeInputsScopeError,
    OutputRefused,
    SubmissionRefused,
    current_bindings,
    declare_input_binding,
    declare_output_binding,
    read_outputs,
    revoke_input_binding,
    revoke_output_binding,
    submit_input,
)

logger = logging.getLogger(__name__)

ERROR_CODES: Mapping[type, tuple[int, str]] = {
    UnsupportedObjectType: (status.HTTP_422_UNPROCESSABLE_ENTITY, "unsupported_object_type"),
    ports.StoreRefusal: (status.HTTP_422_UNPROCESSABLE_ENTITY, "store_refused"),
    KnowledgeInputsAuthorizationError: (status.HTTP_403_FORBIDDEN, "forbidden"),
    KnowledgeInputsScopeError: (status.HTTP_403_FORBIDDEN, "forbidden"),
    BindingDeclarationError: (status.HTTP_400_BAD_REQUEST, "invalid_declaration"),
    KnowledgeInputsError: (status.HTTP_400_BAD_REQUEST, "invalid_request"),
    BindingNotDeclared: (status.HTTP_404_NOT_FOUND, "binding_not_declared"),
    BindingRevoked: (status.HTTP_409_CONFLICT, "binding_revoked"),
    KnowledgeInputsConflict: (status.HTTP_409_CONFLICT, "idempotency_conflict"),
    SubmissionRefused: (status.HTTP_422_UNPROCESSABLE_ENTITY, "outside_binding"),
    OutputRefused: (status.HTTP_422_UNPROCESSABLE_ENTITY, "outside_binding"),
    ports.KnowledgeInputsUnavailable: (status.HTTP_503_SERVICE_UNAVAILABLE, "intake_unavailable"),
}


def _request_id(request: Any) -> str:
    supplied = str(request.headers.get("X-Request-Id") or "").strip()
    return supplied[:255] or f"knowledge-inputs:{uuid.uuid4()}"


def _error_response(exc: Exception) -> Response:
    """Map one refusal onto its typed status and code, most specific class first."""

    for error_type in type(exc).__mro__:
        if error_type in ERROR_CODES:
            status_code, code = ERROR_CODES[error_type]
            return Response(
                {"error": {"code": code, "message": str(exc)}},
                status=status_code,
            )
    logger.exception("Unexpected knowledge input failure")
    return Response(
        {"error": {"code": "store_error", "message": "The store could not complete this request."}},
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )


class KnowledgeInputsView(APIView):
    """Shared request plumbing: trusted context, body validation, typed refusals."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]
    #: The action the minted context authorizes; set by each subclass.
    context_action = "read"

    def _context(self, request: Any, purpose: str) -> InputRequestContext:
        return InputRequestContext.from_authenticated_member(
            request=request,
            action=self.context_action,
            purpose=purpose,
            request_id=_request_id(request),
        )

    def _handled(self, request: Any, purpose: str, run) -> Response:
        try:
            return Response(run(self._context(request, purpose)))
        except Exception as exc:  # noqa: BLE001 - every refusal maps to a typed code
            return _error_response(exc)

    def _validated(self, serializer_class, data: Any) -> Mapping[str, Any]:
        serializer = serializer_class(data=data)
        if not serializer.is_valid():
            raise _BodyRefused(serializer.errors)
        return dict(serializer.validated_data)


class _BodyRefused(KnowledgeInputsError):
    """A request body failed the declared wire shape."""

    def __init__(self, errors: Any) -> None:
        super().__init__(f"request body is not valid: {errors}")
        self.errors = errors


class KnowledgeBindingListView(KnowledgeInputsView):
    """``GET bindings/`` -- the current input and output binding of this organization."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]
    context_action = "read"

    def get(self, request):
        return self._handled(
            request,
            "Read this organization's knowledge bindings.",
            lambda context: current_bindings(context),
        )


class KnowledgeInputBindingView(KnowledgeInputsView):
    """``POST bindings/input/`` -- declare what one client surface may submit."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]
    context_action = "declare"

    def post(self, request):
        def run(context: InputRequestContext):
            body = self._validated(InputBindingDeclarationSerializer, request.data)
            reason = body.pop("reason", "")
            return declare_input_binding(context, body, reason=reason)

        return self._handled(
            request,
            "Declare a knowledge input binding.",
            run,
        )


class KnowledgeOutputBindingView(KnowledgeInputsView):
    """``POST bindings/output/`` -- declare what one client surface may read back."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]
    context_action = "declare"

    def post(self, request):
        def run(context: InputRequestContext):
            body = self._validated(OutputBindingDeclarationSerializer, request.data)
            reason = body.pop("reason", "")
            return declare_output_binding(context, body, reason=reason)

        return self._handled(
            request,
            "Declare a knowledge output binding.",
            run,
        )


class KnowledgeInputBindingRevocationView(KnowledgeInputsView):
    """``POST bindings/input/revoke/`` -- revoke the current input binding."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]
    context_action = "declare"

    def post(self, request):
        def run(context: InputRequestContext):
            body = self._validated(BindingRevocationSerializer, request.data)
            return revoke_input_binding(
                context,
                binding_key=body["binding_key"],
                reason=body["reason"],
            )

        return self._handled(request, "Revoke a knowledge input binding.", run)


class KnowledgeOutputBindingRevocationView(KnowledgeInputsView):
    """``POST bindings/output/revoke/`` -- revoke the current output binding."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]
    context_action = "declare"

    def post(self, request):
        def run(context: InputRequestContext):
            body = self._validated(BindingRevocationSerializer, request.data)
            return revoke_output_binding(
                context,
                binding_key=body["binding_key"],
                reason=body["reason"],
            )

        return self._handled(request, "Revoke a knowledge output binding.", run)


class KnowledgeInputEventView(KnowledgeInputsView):
    """``POST events/`` -- submit one piece of evidence through an active binding."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]
    context_action = "submit"

    def post(self, request):
        def run(context: InputRequestContext):
            body = self._validated(SubmissionSerializer, request.data)
            return submit_input(context, **body)

        return self._handled(
            request,
            "Submit evidence to Organization Knowledge.",
            run,
        )


class KnowledgeOutputView(KnowledgeInputsView):
    """``GET outputs/<kind>/`` -- read one governed output kind."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]
    context_action = "read"

    def get(self, request, kind: str):
        def run(context: InputRequestContext):
            if kind not in OUTPUT_KINDS:
                raise OutputRefused(
                    f"'{kind}' is not a governed output kind; the kinds are: "
                    + ", ".join(OUTPUT_KINDS)
                )
            body = self._validated(OutputReadSerializer, request.query_params)
            return read_outputs(context, kind=kind, **body)

        return self._handled(request, f"Read {kind} knowledge.", run)


__all__ = [
    "ERROR_CODES",
    "KnowledgeBindingListView",
    "KnowledgeInputBindingRevocationView",
    "KnowledgeInputBindingView",
    "KnowledgeInputEventView",
    "KnowledgeOutputBindingRevocationView",
    "KnowledgeOutputBindingView",
    "KnowledgeOutputView",
]
