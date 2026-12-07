"""An approved import in the shape the accepted-knowledge mirror writes.

A source-backed Brain page is not free-floating text: the product's read gate
(:func:`organization_knowledge.brain_reads._source_views`) serves it only while the
page's ``source_projection_id`` names a projection whose current accepted revision is
eligible, needs no access grant the reader lacks, and still has its candidate inputs.
These helpers write exactly that chain -- knowledge object, intake revision, compiled
candidate, accepted projection and accepted revision -- so a test exercises the real
gate instead of a row that merely looks source-backed.

Synthetic material only: no provider is called, no credential is read and no request
leaves the process.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime

from django.utils import timezone

from context_profiles.tenant_scope import bound_organization_leg
from tenancy.context import organization_scope
from organization_knowledge.models import (
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRevision,
    BrainClaim,
    BrainPage,
    KnowledgeCandidate,
    KnowledgeObject,
    KnowledgeRevision,
)

COMPILER_KEY = "account_candidate_compiler"
PUBLISHER_KEY = "accepted_account_publisher"
AUTHORITY_KEY = "account_state_policy"


def _hash(label: str) -> str:
    return hashlib.sha256(f"{label}:{uuid.uuid4()}".encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AcceptedSource:
    """One accepted projection, its current revision, and the object it came from."""

    projection_id: uuid.UUID
    accepted_revision_id: uuid.UUID
    intake_revision_id: uuid.UUID
    provider: str
    source_ref: str
    name: str
    text: str


def accepted_source(
    organization,
    *,
    provider: str,
    source_ref: str,
    name: str,
    text: str,
    required_grants: tuple[str, ...] = (),
    projection_status: str = AcceptedKnowledgeProjection.Status.ACTIVE,
    observed_at: datetime | None = None,
) -> AcceptedSource:
    """Publish one accepted projection this organization's readers may reach."""

    observed_at = observed_at or timezone.now()
    payload = {"name": name, "text": text}
    object_id = uuid.uuid4()
    intake_id = uuid.uuid4()
    candidate_id = uuid.uuid4()
    projection_id = uuid.uuid4()
    accepted_id = uuid.uuid4()

    with organization_scope(organization), bound_organization_leg(organization):
        KnowledgeObject.all_objects.create(
            id=object_id,
            organization=organization,
            provider_key=provider,
            object_type="account",
            source_ref=source_ref,
            status=KnowledgeObject.Status.ACTIVE,
            current_revision_id=None,
            metadata={},
        )
        KnowledgeRevision.all_objects.create(
            id=intake_id,
            organization=organization,
            knowledge_object_id=object_id,
            revision_number=1,
            payload=payload,
            content_hash=_hash("content"),
            request_hash=_hash("request"),
            idempotency_key=f"intake:{uuid.uuid4()}",
            observed_at=observed_at,
        )
        KnowledgeCandidate.all_objects.create(
            id=candidate_id,
            organization=organization,
            source_revision_id=intake_id,
            claim_type="account_state",
            subject_ref=source_ref,
            epistemic_class="observed",
            payload=payload,
            payload_hash=_hash("payload"),
            evidence_hash=_hash("evidence"),
            candidate_hash=_hash("candidate"),
            derivation_hash=_hash("derivation"),
            compiler_key=COMPILER_KEY,
            compiler_version="v1",
            compiler_kind="deterministic",
            derivation={"rule": "copy_verified_state"},
            derivation_manifest={"rule": "copy_verified_state"},
            derivation_manifest_hash=_hash("candidate-manifest"),
            request_hash=_hash("compile-request"),
            idempotency_key=f"compile:{uuid.uuid4()}",
        )
        AcceptedKnowledgeProjection.all_objects.create(
            id=projection_id,
            organization=organization,
            publisher_key=PUBLISHER_KEY,
            object_type="account",
            subject_ref=source_ref,
            status=projection_status,
            current_revision_id=None,
            search_document=f"{name} {text}",
            required_access_grants=list(required_grants),
        )
        AcceptedKnowledgeRevision.all_objects.create(
            id=accepted_id,
            organization=organization,
            projection_id=projection_id,
            candidate_id=candidate_id,
            revision_number=1,
            claim_type="account_state",
            epistemic_class="observed",
            payload=payload,
            payload_hash=_hash("accepted-payload"),
            evidence_hash=_hash("accepted-evidence"),
            candidate_hash=_hash("accepted-candidate"),
            derivation_hash=_hash("accepted-derivation"),
            publisher_key=PUBLISHER_KEY,
            publisher_version="v1",
            authority_key=AUTHORITY_KEY,
            authority_type="deterministic_policy",
            authority_version="v1",
            approval_receipt_ref="",
            admission_receipt={"fixture": "approved_import"},
            derivation={"rule": "copy_verified_state"},
            derivation_manifest={"rule": "copy_verified_state"},
            derivation_manifest_hash=_hash("accepted-manifest"),
            effective_at=observed_at,
            as_of=observed_at,
            request_hash=_hash("accept-request"),
            idempotency_key=f"accept:{uuid.uuid4()}",
        )
        # The guards refuse a pointer that names a row that does not exist yet, so the
        # pointers move after both revisions are written (the lifecycle's own order).
        KnowledgeObject._base_manager.filter(id=object_id).update(current_revision_id=intake_id)
        AcceptedKnowledgeProjection._base_manager.filter(id=projection_id).update(
            current_revision_id=accepted_id
        )
    return AcceptedSource(
        projection_id=projection_id,
        accepted_revision_id=accepted_id,
        intake_revision_id=intake_id,
        provider=provider,
        source_ref=source_ref,
        name=name,
        text=text,
    )


def source_backed_piece(
    organization,
    *,
    slug: str,
    title: str,
    claim_text: str,
    source: AcceptedSource,
    page_type: str = "objection",
    visibility: str = "org",
    visibility_team_key: str = "",
    visibility_roles=None,
    author_ref: str = "",
    observed_at: datetime | None = None,
) -> BrainPage:
    """The read-only Brain page one approved import is mirrored as."""

    observed_at = observed_at or timezone.now()
    with organization_scope(organization), bound_organization_leg(organization):
        page = BrainPage.all_objects.create(
            organization=organization,
            page_type=page_type,
            title=title,
            slug=slug,
            body="",
            status=BrainPage.Status.ACCEPTED,
            as_of=observed_at,
            author_kind=BrainPage.AuthorKind.AGENT,
            author_ref=author_ref or "research_accepted_publisher",
            visibility=visibility,
            visibility_team_key=visibility_team_key,
            visibility_roles=visibility_roles,
            source_projection_id=source.projection_id,
        )
        BrainClaim.all_objects.create(
            organization=organization,
            page=page,
            text=claim_text,
            source_ref=f"{source.provider}:{source.source_ref}",
            source_revision_id=source.accepted_revision_id,
            observed_at=observed_at,
            status=BrainClaim.Status.ACCEPTED,
        )
    return page


__all__ = ["AcceptedSource", "accepted_source", "source_backed_piece"]
