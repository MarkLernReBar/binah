"""Routes for connected sources, mounted at ``/api/v1/sources/``."""

from django.urls import path

from .views import (
    SourceConnectionDetailView,
    SourceConnectionListView,
    SourceConnectionSyncView,
)

app_name = "connected_sources"

urlpatterns = [
    path("", SourceConnectionListView.as_view(), name="connection-list"),
    path("<uuid:connection_id>/", SourceConnectionDetailView.as_view(), name="connection-detail"),
    path(
        "<uuid:connection_id>/sync/",
        SourceConnectionSyncView.as_view(),
        name="connection-sync",
    ),
]
