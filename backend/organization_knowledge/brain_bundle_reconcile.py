"""One curated bundle page becomes a pending native edit, never an acceptance."""
from __future__ import annotations

import hashlib
from typing import Literal, TypedDict

from django.db import transaction
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.rls import tenant_database_unit_if_unbound

from . import brain_review
from .brain_bundle import BrainBundle, _system_context
from .brain_edit_content import SourceState, source_state
from .brain_proposal_preview import _claim_snapshot, _frozen_claims, _page_snapshot
from .models import BrainClaim, BrainPage, BrainPageEdit, BrainPageRevision
from .services import KnowledgeServiceError, _canonical_json


class ReconcileReceipt(TypedDict):
    mode: Literal["plan", "apply"]
    state: Literal["ready", "proposed", "existing", "blocked"]
    body_sha256: str
    organization_id: str
    page_id: str
    slug: str
    edit_id: str | None
    base_version: int
    diff_hash: str
    actor_ref: str
    applied_any_write: bool
    reason: str


def reconcile_page(*, organization, bundle: BrainBundle, slug: str, page_id: str,
                   actor_ref: str, expected_body_sha256: str, apply: bool = False,
                   diff_hash: str = "") -> ReconcileReceipt:
    receipt: ReconcileReceipt = dict(mode="apply" if apply else "plan", state="blocked",
        body_sha256="", organization_id=str(organization.id), page_id=str(page_id), slug=slug,
        edit_id=None, base_version=0, diff_hash="", actor_ref=actor_ref,
        applied_any_write=False, reason="")
    try:
        spec = next((p for p in bundle.pages if p.slug == slug), None)
        if spec is None:
            raise KnowledgeServiceError("bundle has no page with that slug")
        body_hash = hashlib.sha256(spec.body.encode()).hexdigest()
        receipt["body_sha256"] = body_hash
        if body_hash != expected_body_sha256:
            raise KnowledgeServiceError("expected body hash does not match the curated bundle")
        if not actor_ref.startswith("system:"):
            raise KnowledgeServiceError("this command requires a non-person system: actor")
        proposed = SourceState(as_of=spec.as_of, source_refs=list(spec.source_refs) if spec.source_refs is not None else None,
                               confidence=spec.confidence, last_verified=spec.last_verified,
                               review_ttl=spec.review_ttl)
        context = _system_context(organization, actor_id=actor_ref, purpose="brain-page-correction",
                                  request_id=f"brain-page-correction:{page_id}", write=apply)
        alias = current_tenant_db_alias()
        with tenant_database_unit_if_unbound(str(organization.id), using=alias), transaction.atomic(using=alias):
            page = BrainPage.objects.using(alias).for_organization(organization.id).select_for_update().filter(id=page_id, slug=slug).first()
            if page is None or page.status != BrainPage.Status.ACCEPTED:
                raise KnowledgeServiceError("expected accepted page not found")
            if page.page_type != spec.page_type:
                raise KnowledgeServiceError("bundle and page types differ; retyping is outside this correction")
            brain_review._require_native_page(context, page, using=alias)
            latest = (BrainPageRevision.objects.using(alias).for_organization(organization.id)
                      .filter(page=page).order_by("-version").first())
            if latest is None:
                raise KnowledgeServiceError("accepted page has no immutable base revision")
            base_version = latest.version
            receipt["base_version"] = base_version
            accepted = list(BrainClaim.objects.using(alias).for_organization(organization.id)
                            .select_for_update(of=("self",))
                            .filter(page=page, status=BrainClaim.Status.ACCEPTED))
            accepted.sort(key=lambda claim: (claim.observed_at, str(claim.id)))
            frozen = _page_snapshot(latest, _frozen_claims(latest.claims))
            current = _page_snapshot(page, [_claim_snapshot(claim) for claim in accepted])
            if latest.source_state is None:
                current["source_state"] = None
            if frozen != current:
                raise KnowledgeServiceError("accepted page differs from its immutable base revision")
            base = source_state(page).model_dump(mode="json")
            proposed_payload = proposed.model_dump(mode="json")
            manifest = {"organization_id": str(organization.id), "page_id": str(page.id),
                        "slug": slug, "actor_ref": actor_ref, "base_version": base_version,
                        "base_title": page.title, "base_body": page.body, "base_source": base,
                        "page_updated_at": page.updated_at.isoformat(), "title": spec.title,
                        "body_sha256": body_hash, "proposed_source": proposed_payload,
                        "bundle_digest": bundle.digest, "pending": []}
            receipt["diff_hash"] = hashlib.sha256(_canonical_json(manifest).encode()).hexdigest()
            decided = (BrainPageEdit.objects.using(alias).for_organization(organization.id)
                       .filter(page=page, reconcile_hash=receipt["diff_hash"],
                               status__in=[BrainPageEdit.Status.ACCEPTED, BrainPageEdit.Status.DISMISSED])
                       .first())
            if decided is not None:
                receipt["edit_id"] = str(decided.id)
                raise KnowledgeServiceError("this correction was already decided; retry cannot recreate it")
            pending = list(BrainPageEdit.objects.using(alias).for_organization(organization.id).filter(page=page, status=BrainPageEdit.Status.PROPOSED))
            if pending:
                exact = pending[0]
                if (len(pending) != 1 or not exact.reconcile_hash or exact.proposed_by != actor_ref
                    or exact.title != spec.title or exact.body != spec.body or exact.base_version != base_version
                    or exact.base_source_state != base or exact.proposed_source_state != proposed_payload
                    or exact.reconcile_hash != receipt["diff_hash"]):
                    raise KnowledgeServiceError("conflicting pending proposal")
                receipt["diff_hash"] = exact.reconcile_hash
                if apply and diff_hash != exact.reconcile_hash:
                    raise KnowledgeServiceError("diff hash does not match the original proposal")
                receipt.update(state="existing", edit_id=str(exact.id))
                return receipt
            if not apply:
                receipt["state"] = "ready"
                return receipt
            if diff_hash != receipt["diff_hash"]:
                raise KnowledgeServiceError("page or bundle drift: plan again before applying")
            edit = brain_review.propose_page_edit(context, slug=slug, title=spec.title, body=spec.body,
                reason="Curated page correction", proposed_source_state=proposed,
                reconcile_hash=receipt["diff_hash"])
            receipt.update(state="proposed", edit_id=edit["edit_id"], applied_any_write=True)
            return receipt
    except KnowledgeServiceError as exc:
        receipt["reason"] = str(exc)
        return receipt
