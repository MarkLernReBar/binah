"""Trainer URL configuration.

Mount this at ``/api/v1/trainer/`` in the parent urlconf:

    path("api/v1/trainer/", include("trainer.urls"))

Routes (all same-origin, session-cookie authenticated, CSRF-checked on writes):

    GET  sessions/                                            own sessions (org's, for an admin)
    POST sessions/create/                                     create a calibration session (admin)
    GET  sessions/<uuid>/                                     session detail + next pair
    POST sessions/<uuid>/comparisons/                         import authentic pairs (admin)
    POST sessions/<uuid>/comparisons/<uuid>/pick/             record one A/B decision (member)
    POST sessions/<uuid>/prescreen/                           score the pairs (admin)
    POST sessions/<uuid>/approve/                             operator sign-off (admin)
    POST sessions/<uuid>/apply/                               apply the session's outcome (admin)
    POST sessions/<uuid>/recenter/                            start a re-centering session (admin)
    POST sessions/<uuid>/review/                              accept/reject applied weights (admin)
    GET  recenter-runs/                                       scheduled + manual run list
    GET  audit-trail/                                         org-wide trainer audit events
    GET  calibration-history/                                 applied sessions + audit log

``sessions/``, ``sessions/create/`` and the four authoring routes have no
upstream counterpart; see :mod:`trainer.views` for why a standalone screen cannot work
without them.
"""

from django.urls import path

from .views import (
    TrainerAuditTrailView,
    TrainerCalibrationHistoryView,
    TrainerComparisonImportView,
    TrainerComparisonPickView,
    TrainerRecenterRunsView,
    TrainerSessionApplyView,
    TrainerSessionApproveView,
    TrainerSessionCreateView,
    TrainerSessionDetailView,
    TrainerSessionListView,
    TrainerSessionPrescreenView,
    TrainerSessionRecenterView,
    TrainerSessionReviewView,
)

app_name = "trainer"

urlpatterns = [
    path(
        "calibration-history/",
        TrainerCalibrationHistoryView.as_view(),
        name="calibration-history",
    ),
    path(
        "recenter-runs/",
        TrainerRecenterRunsView.as_view(),
        name="recenter-runs",
    ),
    path(
        "audit-trail/",
        TrainerAuditTrailView.as_view(),
        name="audit-trail",
    ),
    path(
        "sessions/",
        TrainerSessionListView.as_view(),
        name="session-list",
    ),
    path(
        "sessions/create/",
        TrainerSessionCreateView.as_view(),
        name="session-create",
    ),
    path(
        "sessions/<uuid:session_id>/",
        TrainerSessionDetailView.as_view(),
        name="session-detail",
    ),
    path(
        "sessions/<uuid:session_id>/comparisons/",
        TrainerComparisonImportView.as_view(),
        name="comparison-import",
    ),
    path(
        "sessions/<uuid:session_id>/comparisons/<uuid:comparison_id>/pick/",
        TrainerComparisonPickView.as_view(),
        name="comparison-pick",
    ),
    path(
        "sessions/<uuid:session_id>/prescreen/",
        TrainerSessionPrescreenView.as_view(),
        name="session-prescreen",
    ),
    path(
        "sessions/<uuid:session_id>/approve/",
        TrainerSessionApproveView.as_view(),
        name="session-approve",
    ),
    path(
        "sessions/<uuid:session_id>/apply/",
        TrainerSessionApplyView.as_view(),
        name="session-apply",
    ),
    path(
        "sessions/<uuid:session_id>/recenter/",
        TrainerSessionRecenterView.as_view(),
        name="session-recenter",
    ),
    path(
        "sessions/<uuid:session_id>/review/",
        TrainerSessionReviewView.as_view(),
        name="session-review",
    ),
]
