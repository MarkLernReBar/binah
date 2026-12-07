"""Explicit organization scoping for this app's ViewSets.

Ported from ``tenancy.viewsets.OrganizationScopedViewSetMixin`` in the source
tree, which this tree does not carry: ``tenancy`` here publishes the RLS bind,
the scoped managers and the middleware, but no ViewSet mixin. The port is
deliberately narrow -- two permission classes, one organization accessor, one
queryset scope -- because that is the whole of what the mixin decides, and a
bigger local copy would be a second tenancy layer free to drift from the first.

Scoping is EXPLICIT here rather than inferred from the ambient context: the
request carries exactly one organization (``request.user.profile.organization``,
after ``tenancy.middleware.TenantContextMiddleware`` has validated it), and every
queryset is filtered by it. An actor with no organization gets ``.none()``, never
an unfiltered queryset.
"""

from __future__ import annotations

from typing import Any

from rest_framework import permissions

from users.permissions import IsOrganizationMember


class OrganizationScopedViewSetMixin:
    """Scope a tenant-owned ViewSet by the authenticated actor's organization."""

    permission_classes = [permissions.IsAuthenticated, IsOrganizationMember]
    organization_field = "organization"
    created_by_field = "created_by"

    def organization(self) -> Any | None:
        profile = getattr(self.request.user, "profile", None)
        return getattr(profile, "organization", None)

    def scope_queryset(self, queryset):
        organization = self.organization()
        if organization is None:
            return queryset.none()
        return queryset.filter(**{self.organization_field: organization})

    def org_filter(self) -> dict[str, Any]:
        organization = self.organization()
        return {self.organization_field: organization} if organization is not None else {}

    def perform_create(self, serializer):
        save_kwargs = self.org_filter()
        if self.created_by_field and hasattr(serializer.Meta.model, self.created_by_field):
            save_kwargs[self.created_by_field] = self.request.user
        serializer.save(**save_kwargs)
