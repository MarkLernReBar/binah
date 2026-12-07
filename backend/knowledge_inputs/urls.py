"""Routes of the knowledge-input boundary.

Mounted by the parent integration at ``api/v1/knowledge-inputs/``:

    path("api/v1/knowledge-inputs/", include("knowledge_inputs.urls"))

The route names are stable and versioned by shape: ``bindings``, ``events`` and
``outputs/<kind>`` are what a client documents, and the request bodies are the
serializers in :mod:`knowledge_inputs.serializers`.
"""

from django.urls import path

from .views import (
    KnowledgeBindingListView,
    KnowledgeInputBindingRevocationView,
    KnowledgeInputBindingView,
    KnowledgeInputEventView,
    KnowledgeOutputBindingRevocationView,
    KnowledgeOutputBindingView,
    KnowledgeOutputView,
)

app_name = "knowledge_inputs"

urlpatterns = [
    path("bindings/", KnowledgeBindingListView.as_view(), name="bindings"),
    path(
        "bindings/input/",
        KnowledgeInputBindingView.as_view(),
        name="declare-input-binding",
    ),
    path(
        "bindings/input/revoke/",
        KnowledgeInputBindingRevocationView.as_view(),
        name="revoke-input-binding",
    ),
    path(
        "bindings/output/",
        KnowledgeOutputBindingView.as_view(),
        name="declare-output-binding",
    ),
    path(
        "bindings/output/revoke/",
        KnowledgeOutputBindingRevocationView.as_view(),
        name="revoke-output-binding",
    ),
    path("events/", KnowledgeInputEventView.as_view(), name="submit-event"),
    path("outputs/<str:kind>/", KnowledgeOutputView.as_view(), name="outputs"),
]
