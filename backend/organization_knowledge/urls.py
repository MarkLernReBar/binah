"""Authenticated product routes for the Organization Knowledge workspace."""

from django.urls import include, path

from .views import (
    KnowledgeAccessGrantDecisionView,
    KnowledgeAccessGrantView,
    KnowledgeCandidateDecisionView,
    KnowledgeCandidateDetailView,
    KnowledgeCandidateListView,
    KnowledgeCandidateTriageView,
    KnowledgeClaimDecisionView,
    KnowledgeClaimDetailView,
    KnowledgeClaimReviewView,
    KnowledgeConflictListView,
    KnowledgeGraphNeighborhoodView,
    KnowledgeIdentityReviewDecisionView,
    KnowledgeIdentityReviewDetailView,
    KnowledgeIdentityReviewListView,
    KnowledgeIdentityReviewTriageView,
    KnowledgeOkfDropView,
    KnowledgeOpenLoopsView,
    KnowledgeSourceRecoveryView,
    KnowledgeWikiBacklinksView,
    KnowledgeWikiCorrectionView,
    KnowledgeWikiExportView,
    KnowledgeWikiIndexView,
    KnowledgeWikiPageView,
    KnowledgeWikiRevisionDetailView,
    KnowledgeWikiRevisionDiffView,
    KnowledgeWikiRevisionListView,
    KnowledgeWikiRevisionRestoreView,
    KnowledgeWorkspaceView,
)
from .brain_note_views import (
    KnowledgeNoteSubmitView,
    KnowledgePageProvenanceView,
)
from .maintenance_review_views import (
    KnowledgeMaintenanceProposalDecisionView,
    KnowledgeMaintenanceProposalListView,
)
from .wiki_catalog_views import (
    CatalogChangesView,
    CatalogGraphPreviewView,
    CatalogGraphView,
    CatalogLinksView,
    CatalogPageNeighborsView,
    CatalogPagesView,
    CatalogSearchView,
    CatalogView,
)

app_name = "organization_knowledge"

urlpatterns = [
    path("wiki/catalog/", CatalogView.as_view(), name="wiki-catalog"),
    path("wiki/catalog/pages/", CatalogPagesView.as_view(), name="wiki-catalog-pages"),
    path("wiki/catalog/changes/", CatalogChangesView.as_view(), name="wiki-catalog-changes"),
    path("wiki/catalog/links/", CatalogLinksView.as_view(), name="wiki-catalog-links"),
    path("wiki/catalog/search/", CatalogSearchView.as_view(), name="wiki-catalog-search"),
    path("wiki/catalog/graph/", CatalogGraphView.as_view(), name="wiki-catalog-graph"),
    path(
        "wiki/catalog/graph/preview/",
        CatalogGraphPreviewView.as_view(),
        name="wiki-catalog-graph-preview",
    ),
    path(
        "wiki/catalog/graph/neighbors/",
        CatalogPageNeighborsView.as_view(),
        name="wiki-catalog-graph-neighbors",
    ),
    path("brain/", include("organization_knowledge.brain_urls")),
    path("notes/", KnowledgeNoteSubmitView.as_view(), name="knowledge-note-submit"),
    path(
        "page-provenance/",
        KnowledgePageProvenanceView.as_view(),
        name="knowledge-page-provenance",
    ),
    path(
        "maintenance-proposals/",
        KnowledgeMaintenanceProposalListView.as_view(),
        name="knowledge-maintenance-proposals",
    ),
    path(
        "maintenance-proposals/decide/",
        KnowledgeMaintenanceProposalDecisionView.as_view(),
        name="knowledge-maintenance-decision",
    ),
    path("workspace/", KnowledgeWorkspaceView.as_view(), name="workspace"),
    path(
        "access-grants/",
        KnowledgeAccessGrantView.as_view(),
        name="access-grant-list",
    ),
    path(
        "access-grants/decision/",
        KnowledgeAccessGrantDecisionView.as_view(),
        name="access-grant-decision",
    ),
    path(
        "sources/<str:provider_key>/recover/",
        KnowledgeSourceRecoveryView.as_view(),
        name="source-recover",
    ),
    path(
        "claims/<uuid:claim_id>/",
        KnowledgeClaimDetailView.as_view(),
        name="claim-detail",
    ),
    path(
        "claims/<uuid:claim_id>/decision/",
        KnowledgeClaimDecisionView.as_view(),
        name="claim-decision",
    ),
    path(
        "claims/<uuid:claim_id>/review/",
        KnowledgeClaimReviewView.as_view(),
        name="claim-review",
    ),
    path("okf-drops/", KnowledgeOkfDropView.as_view(), name="okf-drop"),
    path("candidates/", KnowledgeCandidateListView.as_view(), name="candidate-list"),
    path(
        "candidates/<uuid:candidate_id>/",
        KnowledgeCandidateDetailView.as_view(),
        name="candidate-detail",
    ),
    path(
        "candidates/triage/",
        KnowledgeCandidateTriageView.as_view(),
        name="candidate-triage",
    ),
    path(
        "candidates/<uuid:candidate_id>/decision/",
        KnowledgeCandidateDecisionView.as_view(),
        name="candidate-decision",
    ),
    path("conflicts/", KnowledgeConflictListView.as_view(), name="conflict-list"),
    path(
        "identity-reviews/",
        KnowledgeIdentityReviewListView.as_view(),
        name="identity-review-list",
    ),
    path(
        "identity-reviews/<uuid:review_id>/",
        KnowledgeIdentityReviewDetailView.as_view(),
        name="identity-review-detail",
    ),
    path(
        "identity-reviews/triage/",
        KnowledgeIdentityReviewTriageView.as_view(),
        name="identity-review-triage",
    ),
    path(
        "identity-reviews/<uuid:review_id>/decision/",
        KnowledgeIdentityReviewDecisionView.as_view(),
        name="identity-review-decision",
    ),
    path("open-loops/", KnowledgeOpenLoopsView.as_view(), name="open-loops-list"),
    path("wiki/index/", KnowledgeWikiIndexView.as_view(), name="wiki-index"),
    path("wiki/export/", KnowledgeWikiExportView.as_view(), name="wiki-export"),
    path(
        "wiki/pages/<path:subject_key>/revisions/<uuid:revision_id>/restore/",
        KnowledgeWikiRevisionRestoreView.as_view(),
        name="wiki-revision-restore",
    ),
    path(
        "wiki/pages/<path:subject_key>/revisions/<uuid:revision_id>/",
        KnowledgeWikiRevisionDetailView.as_view(),
        name="wiki-revision-detail",
    ),
    path(
        "wiki/pages/<path:subject_key>/revisions/diff/",
        KnowledgeWikiRevisionDiffView.as_view(),
        name="wiki-revision-diff",
    ),
    path(
        "wiki/pages/<path:subject_key>/revisions/",
        KnowledgeWikiRevisionListView.as_view(),
        name="wiki-revisions",
    ),
    path(
        "wiki/pages/<path:subject_key>/backlinks/",
        KnowledgeWikiBacklinksView.as_view(),
        name="wiki-backlinks",
    ),
    path(
        "wiki/pages/<path:subject_key>/corrections/",
        KnowledgeWikiCorrectionView.as_view(),
        name="wiki-correction",
    ),
    path(
        "wiki/pages/<path:subject_key>/",
        KnowledgeWikiPageView.as_view(),
        name="wiki-page",
    ),
    path(
        "graph/neighborhood/<uuid:node_id>/",
        KnowledgeGraphNeighborhoodView.as_view(),
        name="graph-neighborhood",
    ),
]
