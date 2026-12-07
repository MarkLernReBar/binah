"""Company Brain routes: member page proposals, administrator review, accepted reads."""

from django.urls import path

from .brain_views import (
    BrainCorePackView,
    BrainDreamingApplyLinksView,
    BrainDreamingReportView,
    BrainDreamingSettingsView,
    BrainExternalIngestView,
    BrainKnowledgePrepareView,
    BrainKnowledgeProposalView,
    BrainPageAlwaysOnView,
    BrainPageHistoryView,
    BrainProposalPreviewView,
    BrainPageListView,
    BrainPageRestoreView,
    BrainPageRoleView,
    BrainPageVerifyView,
    BrainPageView,
    BrainRetirementDecisionView,
    BrainRetirementQueueView,
    BrainReviewDecisionView,
    BrainReviewQueueView,
)

urlpatterns = [
    path("core-pack/", BrainCorePackView.as_view(), name="brain-core-pack"),
    path("dreaming/", BrainDreamingReportView.as_view(), name="brain-dreaming-report"),
    path(
        "dreaming/settings/",
        BrainDreamingSettingsView.as_view(),
        name="brain-dreaming-settings",
    ),
    path(
        "dreaming/apply-links/",
        BrainDreamingApplyLinksView.as_view(),
        name="brain-dreaming-apply-links",
    ),
    path("external-ingest/", BrainExternalIngestView.as_view(), name="brain-external-ingest"),
    path("knowledge/", BrainKnowledgeProposalView.as_view(), name="brain-knowledge-proposal"),
    path("knowledge/prepare/", BrainKnowledgePrepareView.as_view(), name="brain-knowledge-prepare"),
    path("retirements/", BrainRetirementQueueView.as_view(), name="brain-retirement-queue"),
    path(
        "retirements/decide/",
        BrainRetirementDecisionView.as_view(),
        name="brain-retirement-decision",
    ),
    path(
        "review-queue/preview/", BrainProposalPreviewView.as_view(), name="brain-proposal-preview"
    ),
    path("review-queue/", BrainReviewQueueView.as_view(), name="brain-review-queue"),
    path(
        "review-queue/decision/",
        BrainReviewDecisionView.as_view(),
        name="brain-review-decision",
    ),
    path("pages/", BrainPageListView.as_view(), name="brain-page-list"),
    path("pages/<slug:slug>/", BrainPageView.as_view(), name="brain-page"),
    path("pages/<slug:slug>/history/", BrainPageHistoryView.as_view(), name="brain-page-history"),
    path("pages/<slug:slug>/restore/", BrainPageRestoreView.as_view(), name="brain-page-restore"),
    path("pages/<slug:slug>/role/", BrainPageRoleView.as_view(), name="brain-page-role"),
    path(
        "pages/<slug:slug>/always-on/",
        BrainPageAlwaysOnView.as_view(),
        name="brain-page-always-on",
    ),
    path("pages/<slug:slug>/verify/", BrainPageVerifyView.as_view(), name="brain-page-verify"),
]
