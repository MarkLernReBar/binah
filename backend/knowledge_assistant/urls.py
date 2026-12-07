"""Routes this app owns, mounted by the project at ``/api/assistant/``.

The mount is the project's line, not this app's:

    path("api/assistant/", include("knowledge_assistant.urls"))

so the dotted URLs are ``api/assistant/scope/``, ``api/assistant/query/``,
``api/assistant/finder/``, ``api/assistant/follow-up/``, ``api/assistant/proposals/``,
``api/assistant/receipts/`` and ``api/assistant/receipts/<uuid>/``. Every one is
same-origin, session-authenticated and CSRF-protected by the project's own
middleware; none of them accepts a token in a query string.
"""

from django.urls import path

from .views import (
    AssistantFinderView,
    AssistantFollowUpView,
    AssistantProposalView,
    AssistantQueryView,
    AssistantReceiptDetailView,
    AssistantReceiptListView,
    AssistantScopeView,
)

app_name = "knowledge_assistant"

urlpatterns = [
    path("scope/", AssistantScopeView.as_view(), name="scope"),
    path("query/", AssistantQueryView.as_view(), name="query"),
    path("finder/", AssistantFinderView.as_view(), name="finder"),
    path("follow-up/", AssistantFollowUpView.as_view(), name="follow-up"),
    path("proposals/", AssistantProposalView.as_view(), name="proposals"),
    path("receipts/", AssistantReceiptListView.as_view(), name="receipts"),
    path("receipts/<uuid:receipt_id>/", AssistantReceiptDetailView.as_view(), name="receipt"),
]
