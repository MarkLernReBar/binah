"""Test urlconf: the identity surface mounted where the product mounts it.

Two extra views exist only in this module. They let a test assert what the
middleware actually attached and that a failing view's writes are rolled back,
instead of inferring either from a product response.
"""

import uuid

from django.db import connections
from django.urls import include, path
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from tenancy.context import get_current_organization, get_current_organization_id
from tenancy.rls import organization_bind_value


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def contract_view(request):
    organization = getattr(request, "organization", None)
    membership = getattr(request, "membership", None)
    principal = getattr(request, "session_principal", None)
    return Response(
        {
            "user_id": request.user.pk,
            "organization_id": str(organization.id) if organization is not None else None,
            "membership_id": str(membership.id) if membership is not None else None,
            "membership_role": getattr(membership, "role", None),
            "principal_org_id": getattr(principal, "org_id", None),
            "principal_amr": list(getattr(principal, "amr", ()) or ()),
            "ambient_org_id": get_current_organization_id(),
            "ambient_org_is_object": get_current_organization() is not None,
            "live_bind": organization_bind_value(connections["default"]),
        }
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def boom_view(request):
    """Write a tenant row, then raise. The middleware must roll the write back."""

    from django.contrib.auth.models import User

    from users.models import Membership

    organization = request.organization
    suffix = uuid.uuid4().hex[:8]
    Membership.all_objects.create(
        organization=organization,
        user=User.objects.create_user(username=f"boom-{suffix}", password="x"),
        role="user",
    )
    raise RuntimeError("view failed after writing")


urlpatterns = [
    path("api/v1/auth/__contract/", contract_view, name="contract"),
    path("api/v1/auth/__boom/", boom_view, name="boom"),
    path("api/v1/auth/", include("users.urls")),
]
