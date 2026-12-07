"""OKF drop -> Company Brain pages (``okf-brain-pages.v1``), the page half of the OKF lane.

``ingest.ingest_okf_drop`` admits a drop as candidate proposals; this module
admits the same bundle format as **pages** through the Company Brain review
queue (:mod:`organization_knowledge.brain_review`). The binding rules:

1. Tenant comes from the request context only; a drop cannot name a tenant.
2. Every page and claim is written ``proposed`` through
   ``brain_review.propose_page`` / ``propose_claim``. A file's
   ``v2_status: accepted`` is a *publisher assertion*: it is preserved on the
   item receipt but never creates a local approval here. Accepting is the
   registered human authority's job (``brain_review.accept`` under a person),
   and this lane never calls it.
3. Every claim cites one of its page's declared sources, and every declared
   source names a ``source`` page that exists in the drop or in the tenant.
4. Source identity is durable and versioned. ``source_ref`` (default the slug)
   and ``source_version`` (default the content hash) name the page's source.
   A changed title/body on a still-pending page is **applied**; a changed
   title/body on an accepted or already-decided page is **flagged**
   (``changes_pending_review``), never edited in place. A page whose title or
   body no longer differs is ``unchanged``.
5. Idempotent: pages are keyed by slug. Re-ingesting the same drop writes
   nothing; a re-ingest that adds claims or fact versions proposes only the new
   ones. A page of a different type under the same slug is refused.
6. Every item has a receipt and a retry posture. One per-item receipt records
   the disposition + ``source_ref``/``source_version`` + retry eligibility, a
   run receipt summarizes the drop, and a refused drop records a failed
   retry-eligible run receipt in its own transaction so a rerun can resume.
7. A removed or vanished source is retired, not kept. ``operation: remove`` and
   a drop that omits a page it previously carried both set the page ``open``
   (excluded from accepted reads and the review queue) and record a ``removed``
   disposition; a retired page cannot be re-admitted.
8. Bounded and atomic: the same bundle caps as the candidate lane, every
   document is parsed and every reference resolved before the first write, and
   all writes happen in one transaction.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import replace
from datetime import datetime
from typing import Any, Mapping, Sequence

from django.db import transaction

from tenancy.connection_manager import current_tenant_db_alias

from .. import brain_review
from ..lifecycle import _record_result
from ..models import (
    BrainClaim,
    BrainFactValue,
    BrainLink,
    BrainPage,
    BrainReviewDecision,
    KnowledgeAccessReceipt,
)
from ..services import (
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _request_hash,
    _validate_context,
)
from .brain_profile import (
    BRAIN_PROFILE_KEY,
    BRAIN_PROFILE_OPERATION_REMOVE,
    BrainPageDocument,
    validate_brain_page,
)
from .ingest import read_okf_drop, split_document_text
from .profile import OkfMalformedDocument, OkfProfileError, parse_frontmatter_yaml

INGEST_AUTHOR_REF = f"okf-brain-ingest:{BRAIN_PROFILE_KEY}"

#: Receipt operations: one per item (the disposition trail) and one per drop
#: (the run-level retry/resume trail).
BRAIN_ITEM_OPERATION = "okf_brain_ingest_item"
BRAIN_RUN_OPERATION = "okf_brain_ingest_run"

#: Per-item dispositions.
DISPOSITION_CREATED = "created"
DISPOSITION_UPDATED = "updated"
DISPOSITION_UNCHANGED = "unchanged"
DISPOSITION_CHANGED_PENDING_REVIEW = "changed_pending_review"
DISPOSITION_REMOVED = "removed"
DISPOSITION_REFUSED = "refused"
# An accepted page a drop no longer carries, or asks to remove, stays accepted until
# a person decides. Only a person's explicit removal retires accepted knowledge.
DISPOSITION_REMOVAL_PENDING_REVIEW = "removal_pending_review"

#: Retry posture recorded per item.
RETRY_SETTLED = "settled"
RETRY_ELIGIBLE = "eligible"


class BrainDropReferenceUnresolved(OkfProfileError):
    """A source page or link target is neither in the drop nor in the tenant."""

    code = "brain_reference_unresolved"


class BrainDropDuplicateSlug(OkfProfileError):
    """Two documents in one drop claim the same page slug."""

    code = "brain_duplicate_slug"


class BrainDropTypeConflict(OkfProfileError):
    """A page with that slug already exists under a different page type."""

    code = "brain_page_type_conflict"


class BrainDropFactVersionConflict(OkfProfileError):
    """A fact version already exists with a different value; history is not edited."""

    code = "brain_fact_version_conflict"


class BrainDropSourceRetired(OkfProfileError):
    """A page was retired by a prior removal; a later upsert cannot resurrect it."""

    code = "brain_source_retired"


def _parse_documents(bundle) -> list[BrainPageDocument]:
    documents: list[BrainPageDocument] = []
    for member in sorted(bundle.documents, key=lambda item: item.bundle_path):
        try:
            text = member.raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise OkfMalformedDocument(f"{member.bundle_path}: document must be UTF-8 text") from exc
        frontmatter_raw, body = split_document_text(text, bundle_path=member.bundle_path)
        documents.append(
            validate_brain_page(
                bundle_path=member.bundle_path,
                content_hash=hashlib.sha256(member.raw).hexdigest(),
                frontmatter=parse_frontmatter_yaml(frontmatter_raw, bundle_path=member.bundle_path),
                body=body,
            )
        )
    return documents


def _check_references(
    organization_id: Any, documents: list[BrainPageDocument]
) -> None:
    in_drop = {doc.slug: doc.page_type for doc in documents}
    if len(in_drop) != len(documents):
        seen: set[str] = set()
        for doc in documents:
            if doc.slug in seen:
                raise BrainDropDuplicateSlug(f"{doc.bundle_path}: slug {doc.slug!r} appears twice in the drop")
            seen.add(doc.slug)
    wanted = {
        slug
        for doc in documents
        for slug in [source.page for source in doc.sources] + [link.target for link in doc.links]
        if slug not in in_drop
    }
    in_tenant = dict(
        BrainPage.objects.for_organization(organization_id)
        .filter(slug__in=wanted)
        .values_list("slug", "page_type")
    )
    known = {**in_tenant, **in_drop}
    for doc in documents:
        for source in doc.sources:
            if source.page not in known:
                raise BrainDropReferenceUnresolved(
                    f"{doc.bundle_path}: source page {source.page!r} is not in the drop or this brain"
                )
            if known[source.page] != "source":
                raise BrainDropReferenceUnresolved(
                    f"{doc.bundle_path}: sources[].page {source.page!r} must be a source page"
                )
        for link in doc.links:
            if link.target not in known:
                raise BrainDropReferenceUnresolved(
                    f"{doc.bundle_path}: link target {link.target!r} is not in the drop or this brain"
                )


def _claim_key(text: str, source_ref: str) -> tuple[str, str]:
    return (text.strip(), source_ref.strip())


# --- source identity, disposition and receipts (B05 O1-O3) -------------------


def _page_author_ref(drop_id: str, doc: BrainPageDocument) -> str:
    """Durable page author identity: the drop id (when declared) then source_ref.

    The drop id leads the string so a later drop can reconcile the pages it
    previously carried (``author_ref__startswith``); the source identity and
    version are recorded on the item receipt.
    """

    return f"{INGEST_AUTHOR_REF}:{drop_id or '-'}:{doc.source_ref}"[:255]


def _retry(posture: str, *, cause: str = "") -> dict[str, Any]:
    return {
        "posture": posture,
        "eligible": posture == RETRY_ELIGIBLE,
        "attempts": 1,
        "cause": cause,
    }


def _action_for(disposition: str) -> str:
    if disposition == DISPOSITION_CREATED:
        return "created"
    if disposition == DISPOSITION_UNCHANGED:
        return "unchanged"
    if disposition == DISPOSITION_REMOVED:
        return "removed"
    return "updated"


def _item_receipt(
    context: KnowledgeRequestContext,
    *,
    document: BrainPageDocument,
    disposition: str,
    retry: Mapping[str, Any],
    started: float,
    page_id: Any | None = None,
) -> dict[str, str]:
    """Record one per-item disposition receipt (B05 O3)."""

    item_context = replace(
        context,
        request_id=f"{context.request_id}:okf-brain-item:{document.slug}",
    )
    result = {
        "disposition": disposition,
        "bundle_path": document.bundle_path,
        "slug": document.slug,
        "page_id": str(page_id) if page_id else None,
        "source_ref": document.source_ref,
        "source_version": document.source_version,
        "operation": document.operation,
        "v2_status": document.v2_status,
        "retry": dict(retry),
    }
    row = _record_result(
        item_context,
        operation=BRAIN_ITEM_OPERATION,
        request_hash=_request_hash(
            BRAIN_ITEM_OPERATION, document.slug, document.content_hash, disposition
        ),
        result=result,
        started=started,
        object_count=1 if page_id else 0,
        metadata={"bundle_path": document.bundle_path, "disposition": disposition},
    )
    return {"receipt_id": str(row.id), "request_id": row.request_id}


def _record_brain_run_refusal(
    context: KnowledgeRequestContext,
    *,
    documents: Sequence[BrainPageDocument],
    drop_id: str,
    error: Exception,
) -> None:
    """Persist the audit trail a rolled-back drop would otherwise lose.

    Knowledge rows stay atomic, but the refusal receipt is written in its own
    transaction so a failed drop has a per-item retry posture a rerun can
    resume from.
    """

    cause = type(error).__name__
    retry = _retry(RETRY_ELIGIBLE, cause=cause)
    items = [
        {
            "bundle_path": document.bundle_path,
            "slug": document.slug,
            "source_ref": document.source_ref,
            "source_version": document.source_version,
            "disposition": DISPOSITION_REFUSED,
            "retry": retry,
        }
        for document in documents
    ]
    result = {
        "drop_id": drop_id,
        "disposition": DISPOSITION_REFUSED,
        "error": cause,
        "message": str(error)[:500],
        "items": items,
        "retry": retry,
    }
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        _record_result(
            replace(context, request_id=f"{context.request_id}:okf-brain-run:refused"),
            operation=BRAIN_RUN_OPERATION,
            request_hash=_request_hash(
                BRAIN_RUN_OPERATION, "refused", cause, [document.slug for document in documents]
            ),
            result=result,
            started=time.monotonic(),
            object_count=0,
            status=KnowledgeAccessReceipt.Status.FAILED,
            metadata={"drop_id": drop_id, "disposition": DISPOSITION_REFUSED},
        )


def _record_brain_run_receipt(
    context: KnowledgeRequestContext,
    *,
    results: Sequence[Mapping[str, Any]],
    reconciled: Sequence[Mapping[str, Any]],
    drop_id: str,
) -> dict[str, str]:
    """Record the run-level disposition/retry summary (B05 O3)."""

    dispositions: dict[str, int] = {}
    for row in results:
        key = str(row["disposition"])
        dispositions[key] = dispositions.get(key, 0) + 1
    for row in reconciled:
        key = str(row["disposition"])
        dispositions[key] = dispositions.get(key, 0) + 1
    slugs = [str(row["slug"]) for row in results]
    result = {
        "drop_id": drop_id,
        "document_count": len(results),
        "reconciled_count": len(reconciled),
        "dispositions": dispositions,
        "slugs": slugs,
        "retry": _retry(RETRY_SETTLED),
    }
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        row = _record_result(
            replace(context, request_id=f"{context.request_id}:okf-brain-run"),
            operation=BRAIN_RUN_OPERATION,
            request_hash=_request_hash(BRAIN_RUN_OPERATION, drop_id, slugs),
            result=result,
            started=time.monotonic(),
            object_count=len(results),
            metadata={"drop_id": drop_id},
        )
    return {"receipt_id": str(row.id), "request_id": row.request_id}


def _retire_page(page: BrainPage) -> None:
    """Retire a page from accepted reads and the review queue, keeping its rows."""

    if page.status != BrainPage.Status.OPEN:
        page.status = BrainPage.Status.OPEN
        page.save(update_fields=["status", "updated_at"])


# --- admission ---------------------------------------------------------------


def _admit_page(
    context: KnowledgeRequestContext, doc: BrainPageDocument, *, drop_id: str
) -> dict[str, Any]:
    org = context.organization_id
    started = time.monotonic()
    author_ref = _page_author_ref(drop_id, doc)
    existing = BrainPage.objects.for_organization(org).filter(slug=doc.slug).first()
    if existing is not None and existing.status == BrainPage.Status.OPEN:
        raise BrainDropSourceRetired(
            f"{doc.bundle_path}: page {doc.slug!r} was retired and cannot be re-admitted"
        )
    claim_inputs = [
        {
            "text": claim.text,
            "source_ref": claim.source_ref,
            "observed_at": claim.observed_at,
            "confidence": claim.confidence,
        }
        for claim in doc.claims
    ]
    notes: list[str] = []
    claims_proposed = 0
    versions_added = 0
    if existing is None:
        brain_review.propose_page(
            context,
            page_type=doc.page_type,
            title=doc.title,
            slug=doc.slug,
            body=doc.body,
            as_of=doc.as_of,
            author_kind=BrainPage.AuthorKind.SYSTEM,
            author_ref=author_ref,
            claims=claim_inputs,
        )
        page = BrainPage.objects.for_organization(org).get(slug=doc.slug)
        disposition = DISPOSITION_CREATED
        claims_proposed = len(claim_inputs)
    else:
        page = existing
        if page.page_type != doc.page_type:
            raise BrainDropTypeConflict(
                f"{doc.bundle_path}: slug {doc.slug!r} already exists as a {page.page_type} page"
            )
        title_changed = page.title != doc.title
        body_changed = page.body.strip("\n") != doc.body
        if title_changed:
            notes.append("title_differs")
        if body_changed:
            notes.append("body_differs")
        page_decided = BrainReviewDecision.objects.for_organization(org).filter(
            page=page, claim__isnull=True
        ).exists()
        can_apply = page.status == BrainPage.Status.PROPOSED and not page_decided
        if (title_changed or body_changed) and can_apply:
            # The source change is applied to the still-pending proposal.
            page.title = doc.title
            page.body = doc.body
            page.as_of = doc.as_of
            page.author_ref = author_ref
            page.save(update_fields=["title", "body", "as_of", "author_ref", "updated_at"])
        have = {
            _claim_key(text, ref)
            for text, ref in BrainClaim.objects.for_organization(org)
            .filter(page=page)
            .values_list("text", "source_ref")
        }
        fresh = [c for c in claim_inputs if _claim_key(c["text"], c["source_ref"]) not in have]
        for claim in fresh:
            brain_review.propose_claim(context, slug=doc.slug, **claim)
        claims_proposed = len(fresh)
        if (title_changed or body_changed) and can_apply:
            disposition = DISPOSITION_UPDATED
        elif title_changed or body_changed:
            # An accepted or already-decided page is never edited in place; the
            # change is flagged for review instead.
            notes.append("changes_pending_review")
            disposition = DISPOSITION_CHANGED_PENDING_REVIEW
        elif fresh:
            disposition = DISPOSITION_UPDATED
        else:
            disposition = DISPOSITION_UNCHANGED

    if doc.values:
        have_values = {
            row.version: row.value
            for row in BrainFactValue.objects.for_organization(org).filter(page=page)
        }
        for value in doc.values:
            if value.version in have_values:
                if have_values[value.version] != value.value:
                    raise BrainDropFactVersionConflict(
                        f"{doc.bundle_path}: fact {doc.slug!r} version {value.version} already holds a different value"
                    )
                continue
            BrainFactValue.objects.create(
                organization_id=org,
                page=page,
                version=value.version,
                value=value.value,
                as_of=value.as_of,
                rationale=value.rationale,
            )
            versions_added += 1
        if versions_added and disposition == DISPOSITION_UNCHANGED:
            disposition = DISPOSITION_UPDATED

    page.refresh_from_db()
    retry = _retry(RETRY_SETTLED)
    receipt = _item_receipt(
        context,
        document=doc,
        disposition=disposition,
        retry=retry,
        started=started,
        page_id=page.id,
    )
    return {
        "bundle_path": doc.bundle_path,
        "content_hash": doc.content_hash,
        "slug": doc.slug,
        "page_type": doc.page_type,
        "page_id": str(page.id),
        "status": page.status,
        "action": _action_for(disposition),
        "disposition": disposition,
        "source_ref": doc.source_ref,
        "source_version": doc.source_version,
        "operation": doc.operation,
        "v2_status": doc.v2_status,
        "claims_proposed": claims_proposed,
        "fact_versions_added": versions_added,
        "notes": notes,
        "retry": retry,
        "receipts": {"item": receipt},
    }


def _remove_document(
    context: KnowledgeRequestContext, doc: BrainPageDocument, *, drop_id: str
) -> dict[str, Any]:
    """Retire the page for an explicit removal (B05 O2).

    An accepted page is retired only by a person. A removal from an agent or the
    system is recorded as pending review and leaves the page accepted.
    """

    org = context.organization_id
    started = time.monotonic()
    page = BrainPage.objects.for_organization(org).filter(slug=doc.slug).first()
    page_id = None
    disposition = DISPOSITION_REMOVED
    if page is not None:
        if page.status == BrainPage.Status.ACCEPTED and _non_person_actor(context):
            disposition = DISPOSITION_REMOVAL_PENDING_REVIEW
        else:
            _retire_page(page)
        page_id = page.id
    retry = _retry(RETRY_SETTLED)
    receipt = _item_receipt(
        context,
        document=doc,
        disposition=disposition,
        retry=retry,
        started=started,
        page_id=page_id,
    )
    pending = disposition == DISPOSITION_REMOVAL_PENDING_REVIEW
    return {
        "bundle_path": doc.bundle_path,
        "content_hash": doc.content_hash,
        "slug": doc.slug,
        "page_type": doc.page_type,
        "page_id": str(page_id) if page_id else None,
        "status": (page.status if pending else BrainPage.Status.OPEN) if page_id else None,
        "action": "flagged" if pending else "removed",
        "disposition": disposition,
        "source_ref": doc.source_ref,
        "source_version": doc.source_version,
        "operation": doc.operation,
        "v2_status": doc.v2_status,
        "claims_proposed": 0,
        "fact_versions_added": 0,
        "notes": [],
        "retry": retry,
        "receipts": {"item": receipt},
    }


def _non_person_actor(context: KnowledgeRequestContext) -> bool:
    return context.actor_id.lower().startswith(brain_review.NON_PERSON_ACTOR_PREFIXES)


def _reconcile_dropped_pages(
    context: KnowledgeRequestContext, *, drop_id: str, present_slugs: set[str]
) -> list[dict[str, Any]]:
    """Retire pages this drop previously carried but no longer does (B05 O2).

    Only a proposed page is retired on absence. An accepted page a drop no longer
    carries is flagged for review and stays accepted: a missing file is not a
    person's decision to remove shared knowledge.
    """

    if not drop_id:
        return []
    org = context.organization_id
    prefix = f"{INGEST_AUTHOR_REF}:{drop_id}:"
    known = list(
        BrainPage.objects.for_organization(org)
        .filter(
            author_ref__startswith=prefix,
            status__in=[BrainPage.Status.PROPOSED, BrainPage.Status.ACCEPTED],
        )
        .values_list("id", "slug", "status")
    )
    removed: list[dict[str, Any]] = []
    for page_id, slug, page_status in known:
        if slug in present_slugs:
            continue
        disposition = DISPOSITION_REMOVED
        if page_status == BrainPage.Status.ACCEPTED:
            disposition = DISPOSITION_REMOVAL_PENDING_REVIEW
        else:
            _retire_page(BrainPage.objects.for_organization(org).get(id=page_id))
        removed.append(
            {
                "page_id": str(page_id),
                "slug": slug,
                "disposition": disposition,
                "retry": _retry(RETRY_SETTLED, cause="absent_from_drop"),
            }
        )
    return removed


def _link_page(context: KnowledgeRequestContext, doc: BrainPageDocument) -> int:
    org = context.organization_id
    source_page = BrainPage.objects.for_organization(org).get(slug=doc.slug)
    wanted = [(link.target, link.anchor) for link in doc.links]
    wanted += [(source.page, f"source: {source.ref}"[:255]) for source in doc.sources if source.page != doc.slug]
    created = 0
    for target_slug, anchor in wanted:
        target = BrainPage.objects.for_organization(org).get(slug=target_slug)
        _, was_created = BrainLink.objects.get_or_create(
            organization_id=org, source_page=source_page, target_page=target, anchor_text=anchor
        )
        created += int(was_created)
    return created


def admit_brain_documents(
    context: KnowledgeRequestContext,
    documents: list[BrainPageDocument],
    *,
    drop_id: str = "",
) -> dict[str, Any]:
    """Admit validated page documents atomically; shared by drops and single uploads."""

    _validate_context(context, write=True)
    alias = current_tenant_db_alias()
    results: list[dict[str, Any]] = []
    reconciled: list[dict[str, Any]] = []
    links_created = 0
    try:
        with transaction.atomic(using=alias):
            _bind_database_scope(context, using=alias)
            _check_references(context.organization_id, documents)
            for doc in documents:
                if doc.operation == BRAIN_PROFILE_OPERATION_REMOVE:
                    results.append(_remove_document(context, doc, drop_id=drop_id))
                else:
                    results.append(_admit_page(context, doc, drop_id=drop_id))
            for doc in documents:
                if doc.operation != BRAIN_PROFILE_OPERATION_REMOVE:
                    links_created += _link_page(context, doc)
            reconciled = _reconcile_dropped_pages(
                context, drop_id=drop_id, present_slugs={doc.slug for doc in documents}
            )
    except KnowledgeServiceError as exc:
        _record_brain_run_refusal(context, documents=documents, drop_id=drop_id, error=exc)
        raise
    run_receipt = _record_brain_run_receipt(
        context, results=results, reconciled=reconciled, drop_id=drop_id
    )
    return {
        "documents": results,
        "links_created": links_created,
        "reconciled": reconciled,
        "run_receipt": run_receipt,
    }


def ingest_brain_drop(context: KnowledgeRequestContext, source: Any) -> dict[str, Any]:
    """Admit one OKF drop as Company Brain pages; whole-drop atomic.

    Returns per-document page ids, dispositions and statuses. Any refusal raises
    a typed :class:`OkfProfileError` (``.code``) and leaves no knowledge row
    behind, but records a failed, retry-eligible run receipt so a rerun can
    resume.
    """

    _validate_context(context, write=True)
    bundle = read_okf_drop(source)
    documents = _parse_documents(bundle)
    if not documents:
        raise OkfMalformedDocument("OKF drop contains no documents to admit")
    drop_id = str(bundle.index_frontmatter.get("okf_drop_id") or "").strip()
    if drop_id and (":" in drop_id or len(drop_id) > 128):
        raise OkfMalformedDocument(
            "index.md okf_drop_id must be a colon-free token of at most 128 characters"
        )
    admitted = admit_brain_documents(context, documents, drop_id=drop_id)
    return {
        "profile": BRAIN_PROFILE_KEY,
        "drop_id": drop_id,
        "bundle": {
            "entry_count": bundle.entry_count,
            "document_count": len(documents),
            "total_bytes": bundle.total_bytes,
            "index_frontmatter": dict(bundle.index_frontmatter),
        },
        **admitted,
    }


def propose_upload_page(
    context: KnowledgeRequestContext,
    *,
    upload_ref: str,
    note: str,
    observed_at: datetime,
) -> dict[str, Any]:
    """File one operator upload as a ``source`` page proposal through the same lane.

    Used by the motion-brief upload path so an upload is a reviewable Brain page and
    not only a candidate. The page is keyed by the upload reference, cites it, and is
    always a proposal (``v2_status: proposed``).
    """

    ref = str(upload_ref or "").strip()
    if not ref:
        raise OkfMalformedDocument("upload_ref must not be blank")
    digest = hashlib.sha256(ref.encode("utf-8")).hexdigest()
    slug = f"upload-{digest[:16]}"
    statement = f"Operator upload recorded: {ref}"
    if str(note or "").strip():
        statement = f"{statement}. Note: {str(note).strip()}"
    document = validate_brain_page(
        bundle_path=f"upload/{slug}.md",
        content_hash=digest,
        frontmatter={
            "okf_version": "0.2",
            "title": f"Upload: {ref}"[:255],
            "type": "source",
            "slug": slug,
            "as_of": observed_at.isoformat(),
            "v2_status": "proposed",
            "source_ref": f"upload:{ref}",
            "sources": [{"ref": f"upload:{ref}", "page": slug}],
            "claims": [
                {
                    "text": statement,
                    "source_ref": f"upload:{ref}",
                    "observed_at": observed_at.isoformat(),
                    "v2_status": "proposed",
                }
            ],
        },
        body=f"Operator upload {ref}.\n",
    )
    return admit_brain_documents(context, [document])["documents"][0]


__all__ = [
    "BrainDropDuplicateSlug",
    "BrainDropFactVersionConflict",
    "BrainDropReferenceUnresolved",
    "BrainDropSourceRetired",
    "BrainDropTypeConflict",
    "admit_brain_documents",
    "ingest_brain_drop",
    "propose_upload_page",
]
