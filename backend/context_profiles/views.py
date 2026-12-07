"""API views for Context Profiles."""

from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from users.access_roles import (
    TENANT_ADMIN_ROLES,
    normalize_platform_role,
    resolve_actor_platform_role,
)

from .models import ContextProfile
from .serializers import ContextProfileSelectionSerializer, ContextProfileSerializer
from .selectors import ContextProfileSelectionError, require_context_profile
from .viewsets import OrganizationScopedViewSetMixin


def _manager(model=ContextProfile):
    """Unscoped manager access, mirroring ``selectors._manager``.

    ``objects`` is replaced by a context-scoped manager in this tree
    (``tenancy.scoping``) that returns ``.none()`` when no ambient organization
    is bound. The request's organization is not an ambient bind for every
    caller of this viewset: ``APIClient.force_authenticate`` and any
    non-middleware caller reach the view with the contextvar unset, so a scoped
    read would answer 404 for a row the organization owns. Isolation comes from
    the explicit organization filter the mixin applies, which is the same
    predicate the ambient manager would have added.
    """

    return getattr(model, "all_objects", model._base_manager)


def _request_organization(request):
    if hasattr(request.user, "profile"):
        return request.user.profile.organization
    return None


def _is_org_admin(user) -> bool:
    """Resolve the ACTOR'S authority, not the mirror.

    ``UserProfile.role`` is a MIRROR of ``Membership.role`` in this tree
    (``users.models`` says so, and ``users.access_roles`` is the only resolver),
    and only the write paths that change authority realign it. Reading the
    mirror here produced a split brain: an actor whose membership was revoked,
    or whose profile was deactivated, kept whatever the mirror said. The
    resolver is authoritative including revocation.

    Lossless in the admitting direction. The predicate this REPLACED read
    ``profile.role in {"admin", "superadmin"} or profile.is_superadmin``, and
    that ``is_superadmin`` was itself ``role == "superadmin"`` -- so the second
    disjunct was wholly subsumed by the first and the predicate was already
    exactly role-in-``TENANT_ADMIN_ROLES``. Stated in the past on purpose: this
    is a claim about the predicate as it stood. Strictly tightening in the
    denying direction: the mirror admitted a deactivated user, a deactivated
    profile and a revoked membership, and the resolver denies all three.

    The organization is the actor's own, matching
    ``OrganizationScopedViewSetMixin.organization()``, so no cross-organization
    path opens here. Normalization is not optional: the resolver publishes a
    stripped but not lowercased role.
    """

    profile = getattr(user, "profile", None)
    organization = getattr(profile, "organization", None)
    if organization is None:
        return False
    return (
        normalize_platform_role(resolve_actor_platform_role(actor=user, organization=organization))
        in TENANT_ADMIN_ROLES
    )


class ContextProfileViewSet(OrganizationScopedViewSetMixin, viewsets.ModelViewSet):
    """Org-scoped context profiles for agent context-pack selection."""

    serializer_class = ContextProfileSerializer

    def get_queryset(self):
        qs = self.scope_queryset(_manager().all())
        is_active = self.request.query_params.get("is_active")
        if is_active is not None:
            qs = qs.filter(is_active=str(is_active).lower() == "true")
        surface = str(self.request.query_params.get("surface") or "").strip()
        if surface:
            ids = [
                profile.id
                for profile in qs
                if not (profile.applies_to_surfaces or [])
                or surface in (profile.applies_to_surfaces or [])
            ]
            qs = qs.filter(id__in=ids)
        engine = str(self.request.query_params.get("engine") or "").strip()
        if engine:
            ids = [
                profile.id
                for profile in qs
                if not (profile.applies_to_engines or [])
                or engine in (profile.applies_to_engines or [])
            ]
            qs = qs.filter(id__in=ids)
        return qs.order_by("-is_default", "name")

    @action(detail=False, methods=["get"], url_path="selection")
    def selection(self, request, *args, **kwargs):
        """Return only profiles eligible for outbound Sequence Builder selection."""
        queryset = self.get_queryset().filter(is_active=True)
        profiles = []
        for profile in queryset:
            try:
                selected = require_context_profile(
                    organization=self.organization(),
                    engine_key="outbound_engine",
                    surface_key="sequence_builder",
                    requested=str(profile.id),
                )
                require_context_profile(
                    organization=self.organization(),
                    engine_key="outbound_engine",
                    surface_key="content_generation",
                    requested=str(selected.id),
                )
            except ContextProfileSelectionError:
                continue
            profiles.append(profile)
        return Response(
            ContextProfileSelectionSerializer(profiles, many=True).data,
            status=status.HTTP_200_OK,
        )

    def _require_admin(self):
        if not _is_org_admin(self.request.user):
            raise PermissionDenied("Only organization admins can manage context profiles.")

    def create(self, request, *args, **kwargs):
        self._require_admin()
        return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        self._require_admin()
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        self._require_admin()
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        self._require_admin()
        return super().destroy(request, *args, **kwargs)

    def perform_create(self, serializer):
        org = _request_organization(self.request)
        serializer.save(
            organization=org,
            created_by=self.request.user,
            updated_by=self.request.user,
        )

    def perform_update(self, serializer):
        serializer.save(updated_by=self.request.user)
