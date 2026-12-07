"""Authentication and identity views.

One credential path: email + password against Django's ``auth.User``, minting an
httpOnly session cookie. No token endpoints, no identity provider.

The login view is where the "never trust a client-supplied tenant or role"
rule is enforced: the request body names an EMAIL and a PASSWORD and nothing
else. The organization comes from the authenticated account's own profile, the
role comes from the authority resolver, and the session claim that the tenant
middleware later verifies is minted here from those -- never from the payload.
"""

import logging

from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.middleware.csrf import get_token
from django.utils import timezone
from rest_framework import mixins, permissions, status, viewsets
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from users.access_roles import active_membership
from users.models import Organization, UserProfile
from users.permissions import (
    IsOrganizationMember,
    IsOwnProfileForWrites,
    effective_request_organization,
)
from users.serializers import (
    LoginSerializer,
    OrganizationSerializer,
    UserProfileSerializer,
    session_identity_payload,
)
from users.session_service import mint_session, terminate_session
from users.session_status import SessionStatus

logger = logging.getLogger(__name__)


class LoginView(APIView):
    """Password login that mints the session cookie.

    Django's default ``auth.User`` does not enforce unique email addresses, so
    the lookup is a LIST and each candidate is authenticated with its own
    username. That is not a convenience: a person may hold one account per
    organization on the same address, and picking the first row by email would
    either authenticate the wrong account or refuse a correct credential.
    """

    permission_classes = [permissions.AllowAny]
    authentication_classes: list = []

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
        except DRFValidationError as error:
            # Malformed input is 400, not 500. A user who types a bare word into
            # the email field should not see an internal-error page.
            return Response(
                {"error": "Invalid login payload", "details": error.detail},
                status=status.HTTP_400_BAD_REQUEST,
            )

        email = serializer.validated_data["email"]
        password = serializer.validated_data["password"]

        candidates = list(
            User.objects.filter(email__iexact=email, is_active=True).order_by("id")[:5]
        )
        authenticated_user = None
        for candidate in candidates:
            authenticated_user = authenticate(
                request, username=candidate.username, password=password
            )
            if authenticated_user is not None:
                break

        if authenticated_user is None:
            # ONE message for "no such account" and "wrong password". After this
            # point the person has proven the credential, so the refusals below
            # may be specific without becoming an oracle.
            return Response(
                {"error": "Invalid email or password"},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        profile = getattr(authenticated_user, "profile", None)
        if profile is None:
            return Response(
                {"error": "User profile not configured"},
                status=status.HTTP_403_FORBIDDEN,
            )

        organization = getattr(profile, "organization", None)
        if organization is None:
            return Response(
                {"error": "Account is not assigned to an organization"},
                status=status.HTTP_403_FORBIDDEN,
            )
        if not getattr(profile, "is_active", False) or not getattr(
            authenticated_user, "is_active", False
        ):
            return Response(
                {"error": "Account is deactivated"}, status=status.HTTP_403_FORBIDDEN
            )
        if not getattr(organization, "is_active", False):
            return Response(
                {"error": "Workspace is not accepting requests"},
                status=status.HTTP_403_FORBIDDEN,
            )

        # THE ROLE AUTHORITY, READ BEFORE THE SESSION IS MINTED. A profile with
        # no active membership resolves no role, and a session minted for it
        # would be refused by the tenant middleware on the next request with a
        # confusing "membership revoked". Refusing here names the real cause.
        if active_membership(organization=organization, user=authenticated_user) is None:
            return Response(
                {"error": "Account is not a member of this organization"},
                status=status.HTTP_403_FORBIDDEN,
            )

        user_data = session_identity_payload(
            user=authenticated_user, profile=profile, organization=organization
        )

        UserProfile.all_objects.filter(pk=profile.pk).update(last_active_at=timezone.now())

        mint_session(
            request,
            user=authenticated_user,
            org_id=str(organization.id),
            amr=("pwd",),
        )
        # Reading the CSRF token here makes CsrfViewMiddleware issue the
        # non-httpOnly ``csrftoken`` cookie alongside ``sessionid``, which the
        # SPA needs to echo on unsafe methods.
        get_token(request)

        return Response({"authenticated": True, "user": user_data})


class LogoutView(APIView):
    """Flush the session. Idempotent: a signed-out caller may call it again."""

    permission_classes = [permissions.AllowAny]

    def post(self, request):
        terminate_session(request)
        return Response({"authenticated": False})


class SessionStatusView(APIView):
    """Anonymous-safe boot probe. Answers 200 in both arms, never 401."""

    permission_classes = [permissions.AllowAny]

    def get(self, request):
        return Response(SessionStatus.for_request(request).public_dict())


class OrganizationViewSet(mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """The request organization, and nothing else.

    ``get_queryset`` is narrowed to the request organization rather than relying
    on the permission class alone: a permission class that forgets to run on a
    custom action would otherwise expose every tenant's row.
    """

    serializer_class = OrganizationSerializer
    permission_classes = [IsOrganizationMember]

    def get_queryset(self):
        organization = effective_request_organization(self.request)
        if organization is None:
            return Organization.objects.none()
        return Organization.objects.filter(id=organization.id)


class UserProfileViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """The organization's people directory, with self-service writes.

    Reads are organization-wide; writes are self-only, enforced by
    ``IsOwnProfileForWrites`` at the OBJECT level (the permission class on the
    viewset is request-level and does not reach the object by itself). There is no
    ``destroy``: ``UserProfile.user`` is a OneToOne, so a deleted profile leaves
    the account with no organization and permanently locks that person out.
    """

    serializer_class = UserProfileSerializer
    permission_classes = [IsOrganizationMember, IsOwnProfileForWrites]
    http_method_names = ["get", "patch", "put", "head", "options"]

    def get_queryset(self):
        organization = effective_request_organization(self.request)
        if organization is None:
            return UserProfile.all_objects.none()
        return (
            UserProfile.all_objects.filter(organization=organization)
            .select_related("user", "organization")
            .order_by("-created_at")
        )

    def get_serializer_context(self):
        context = super().get_serializer_context()
        queryset = self.filter_queryset(self.get_queryset())
        if self.action == "list":
            organization = effective_request_organization(self.request)
            if organization is not None:
                from users.access_roles import resolve_actor_platform_roles

                context["resolved_roles"] = resolve_actor_platform_roles(
                    profiles=list(queryset)
                )
        return context
