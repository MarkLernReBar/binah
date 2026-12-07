"""Test urlconf: this app's routes mounted where the product mounts them.

The product urlconf (``binah/urls.py``) is owned by the parent integration thread.
This module states the one line that thread adds, so the route prefix the tests
exercise is the prefix the product serves:

    path("api/v1/knowledge-inputs/", include("knowledge_inputs.urls"))

``__ports/`` is test-only: it reports which Organization Knowledge ports are wired,
so a test can prove the fail-closed state instead of inferring it from a 503.
"""

from django.urls import include, path
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from knowledge_inputs import ports


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def ports_contract(request):
    return Response(
        {
            "intake_delivery_registered": ports.intake_delivery_registered(),
            "output_kinds": list(ports.registered_output_kinds()),
        }
    )


urlpatterns = [
    path("api/v1/knowledge-inputs/__ports/", ports_contract, name="ports-contract"),
    path("api/v1/knowledge-inputs/", include("knowledge_inputs.urls")),
]
