"""The pull loop: bounded pages, per-change idempotency, durable checkpoints.

The order of operations is the whole design, so it is stated once here rather than
rediscovered at each call site:

1. **Read the connection, then stop holding it.** The row is read in a short
   transaction; no transaction stays open while a provider is called. A slow or
   hanging adapter therefore cannot pin a database connection for its duration.
2. **Recheck before every provider call AND before storing what it returned.**
   The recheck is a fresh read inside its own transaction, comparing ``enabled``,
   the consent flags, the ciphertext fingerprint, and the checkpoint. A source
   disabled mid-run stops immediately, and a page that arrives after the workspace
   withdrew the source is NOT proposed: consent to review is checked at the moment
   material would enter review, not only at the moment the read started.
3. **Propose first, checkpoint second.** Each item's material goes through
   ``brain_external_ingest.ingest_external_signal`` — the governed review door —
   before anything is written to the cursor. A run that dies between a proposal
   and its checkpoint loses nothing: the next pull re-reads the same page, and
   every already-proposed item is recognised (the receipt's content hash, and the
   review door's own ``source_ref`` dedupe) and skipped. A cursor can therefore
   never point past material that was not durably proposed.
4. **A page with unusable material does not move the cursor.** If an adapter
   returned an item the seam could not normalize, or proposing one item raised,
   the page is reported ``partial`` with a code naming what must be fixed, and the
   checkpoint stays where it was. Advancing past items nobody stored would lose
   them silently, and re-reading the same page is cheap because everything already
   proposed is recognised by hash.
5. **An older version never replaces a newer one.** Each receipt records the
   provider's own time for the version it holds. A re-delivery of an older version
   (two overlapping walks, or a provider reordering a page) is counted and
   ignored: it cannot revert the content or the supersession pointer of a newer
   version that was already proposed.
6. **The checkpoint write is fenced.** It runs inside one transaction that holds
   the row and re-checks ``enabled``, the credential fingerprint and the exact
   cursor it expected. The loser of a concurrent sync writes nothing at all — it
   does not move the winner's cursor backwards and does not claim the winner's
   result as its own.

Bounded on purpose: at most ``max_pages`` provider calls per run, at most
``integration.MAX_ITEMS_PER_PAGE`` items per page, and at most
``model_budget`` model calls per run. When a page budget is spent and the provider
says there is more, the stored cursor IS the continuation and the connection
reports ``partial``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from organization_knowledge import brain_external_ingest, brain_review, brain_supersede
from organization_knowledge.models import BrainClaim
from organization_knowledge.services import (
    KnowledgeAuthorizationError,
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _validate_context,
)
from tenancy.connection_manager import current_tenant_db_alias

from . import classification, integration, model_assist, secrets
from .errors import (
    SourceCredentialError,
    SourceDisabled,
    SourceError,
    SourceNotFound,
    SourceProviderError,
    SourceStateChanged,
    SourceValidationError,
)
from .models import SourceConnection, SourceItemProposal
from .scope import bind_organization

logger = logging.getLogger(__name__)

#: Provider calls per scheduled run. Three bounded pages every hour keeps a busy
#: feed converging through the cursor without a long-held worker.
MAX_PAGES_PER_SCHEDULED_RUN = 3

#: Provider calls per interactive sync. One: an HTTP request must stay short, and
#: the cursor makes a second press a continuation rather than a restart.
MAX_PAGES_PER_INTERACTIVE_RUN = 1

#: Enabled connections one scheduled delivery considers. The fan-out rotates on
#: ``last_synced_at`` (see :func:`sync_organization_connections`), so this is a
#: per-delivery batch size, not a permanent cut-off.
MAX_CONNECTIONS_PER_SCHEDULED_RUN = 50

#: Why a page did not advance the cursor. Stored as ``last_error`` so the operator
#: sees the code and can act on it; never a bare failure.
PAGE_INVALID_ITEMS = "invalid_item"
PAGE_PROPOSAL_ERROR = "proposal_error"


@dataclass(frozen=True, slots=True)
class SyncResult:
    """What one synchronized connection did, in the terms the API reports."""

    connection_id: str
    status: str
    new_count: int = 0
    unchanged_count: int = 0
    skipped_count: int = 0
    pages: int = 0
    has_more: bool = False
    error: str = ""
    model_state: str = ""
    model_reason: str = ""


@dataclass(frozen=True, slots=True)
class _Snapshot:
    """Immutable view of one connection taken at the start of a run."""

    id: uuid.UUID
    provider: str
    locator: str
    label: str
    enabled: bool
    share_with_workspace: bool
    model_assisted: bool
    token_ciphertext: str
    token_fingerprint: str
    cursor: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _Proposal:
    """The result of offering one item to the review door."""

    outcome: str  # "proposed" | "duplicate" | "rejected"
    page_id: uuid.UUID | None = None
    claim_id: uuid.UUID | None = None
    reason: str = ""


@dataclass(slots=True)
class _PageCounts:
    """What one page did, plus anything that forbids advancing past it."""

    new: int = 0
    unchanged: int = 0
    skipped: int = 0
    stale: int = 0
    error: str = ""
    #: Set when the page must not be checkpointed.
    blocking: str = ""
    model_state: str = ""
    model_reason: str = ""


# ---------------------------------------------------------------------------
# tenant scope
# ---------------------------------------------------------------------------


def _bind_scope(context: KnowledgeRequestContext, using: str) -> None:
    """Bind this organization to Postgres for the enclosing transaction."""

    bind_organization(context.organization_id, using=using)


def _unscoped(model: Any) -> Any:
    """The manager that is not narrowed by the ambient organization.

    Every read below names its organization explicitly, exactly like the
    Organization Knowledge schedule families: the worker path may run with no
    ambient tenant, where the scoped manager answers ``.none()``.
    """

    return model.all_objects


# ---------------------------------------------------------------------------
# page 1: the connection
# ---------------------------------------------------------------------------


def _snapshot(
    context: KnowledgeRequestContext, connection_id: Any, using: str
) -> _Snapshot | None:
    """Read one connection in its own short transaction, or ``None``."""

    with transaction.atomic(using=using):
        _bind_scope(context, using)
        row = (
            _unscoped(SourceConnection)
            .using(using)
            .filter(organization_id=context.organization_id, id=connection_id)
            .first()
        )
        if row is None:
            return None
        return _Snapshot(
            id=row.id,
            provider=row.provider,
            locator=row.locator,
            label=row.label,
            enabled=row.enabled,
            share_with_workspace=row.share_with_workspace,
            model_assisted=row.model_assisted,
            token_ciphertext=row.token_ciphertext,
            token_fingerprint=row.token_fingerprint,
            cursor=dict(row.cursor or {}),
        )


def _assert_current(
    context: KnowledgeRequestContext,
    snapshot: _Snapshot,
    using: str,
    *,
    expected_cursor: dict[str, Any],
) -> None:
    """Refuse to keep pulling with a credential the workspace has withdrawn."""

    with transaction.atomic(using=using):
        _bind_scope(context, using)
        row = (
            _unscoped(SourceConnection)
            .using(using)
            .filter(organization_id=context.organization_id, id=snapshot.id)
            .only("enabled", "share_with_workspace", "token_fingerprint", "cursor")
            .first()
        )
        if row is None or not row.enabled:
            raise SourceStateChanged("this source is no longer enabled")
        if not row.share_with_workspace:
            raise SourceStateChanged(
                "this source's consent to share material with review was withdrawn"
            )
        if row.token_fingerprint != snapshot.token_fingerprint:
            raise SourceStateChanged("this source's credential was replaced during the sync")
        if dict(row.cursor or {}) != dict(expected_cursor or {}):
            raise SourceStateChanged("another sync advanced this source during the run")


# ---------------------------------------------------------------------------
# idempotency ledger and provenance
# ---------------------------------------------------------------------------


def _content_hash(material: Any) -> str:
    """The idempotency key for exactly the content review would receive."""

    canonical = json.dumps(
        {
            "title": str(material.title or "")[: classification.MAX_TITLE_CHARS],
            "text": str(material.text or "")[: classification.MAX_MATERIAL_CHARS],
            "url": str(material.url or ""),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _receipt(
    context: KnowledgeRequestContext,
    snapshot: _Snapshot,
    external_id: str,
    using: str,
) -> SourceItemProposal | None:
    return (
        _unscoped(SourceItemProposal)
        .using(using)
        .filter(
            organization_id=context.organization_id,
            connection_id=snapshot.id,
            external_id=external_id,
        )
        .first()
    )


def _accepted_claim_id(
    context: KnowledgeRequestContext,
    connection_id: Any,
    provider: str,
    external_id: str,
    using: str,
) -> uuid.UUID | None:
    """The accepted fact THIS CONNECTION's earlier version of the item became, if any.

    Matched on the connection-bound provenance prefix, so it does not matter which
    content version was accepted — that is the version a new edit supersedes — and
    another connection's item with the same provider id can never be matched.
    """

    base = classification.source_ref_base(connection_id, provider, external_id)
    row = (
        BrainClaim.objects.using(using)
        .for_organization(context.organization_id)
        .filter(
            source_ref__startswith=f"{base}:",
            status=BrainClaim.Status.ACCEPTED,
        )
        .order_by("-observed_at", "-id")
        .values("id")
        .first()
    )
    return row["id"] if row else None


def _ensure_supersession(
    context: KnowledgeRequestContext,
    *,
    page_id: uuid.UUID | None,
    accepted_id: uuid.UUID | None,
    using: str,
) -> bool:
    """Point the new proposal at the accepted version it would replace.

    This is a RECOMMENDATION, not a change to accepted knowledge: review still
    decides. ``True`` means the pointer is in place (or was already), ``False``
    means the door refused it and a reviewer will see the new page without the
    retirement suggestion — reported by the caller rather than swallowed.
    """

    if page_id is None or accepted_id is None:
        return True
    claim = (
        BrainClaim.objects.using(using)
        .for_organization(context.organization_id)
        .filter(page_id=page_id, status=BrainClaim.Status.PROPOSED)
        .order_by("observed_at", "id")
        .first()
    )
    if claim is None:
        return True
    if claim.supersedes_claim_id == accepted_id:
        return True
    try:
        brain_supersede.propose_replacement(
            context, new_page_id=page_id, old_claim_id=accepted_id
        )
    except (KnowledgeServiceError, KnowledgeAuthorizationError, KnowledgeNotFound) as exc:
        logger.warning(
            "connected source supersession not recorded: connection=%s page=%s reason=%s",
            context.request_id,
            page_id,
            type(exc).__name__,
        )
        return False
    return True


def _propose(
    context: KnowledgeRequestContext,
    snapshot: _Snapshot,
    material: Any,
    content_hash: str,
    accepted_id: uuid.UUID | None,
    suggestion: model_assist.Classification | None,
    using: str,
) -> _Proposal:
    """Offer one item to the governed review door."""

    source_ref = classification.source_ref_for(
        snapshot.id, snapshot.provider, material.external_id, content_hash
    )
    payload = classification.build_signal_payload(
        connection_id=snapshot.id,
        provider=snapshot.provider,
        label=snapshot.label,
        material=material,
        source_ref=source_ref,
        supersedes_claim_id=str(accepted_id) if accepted_id is not None else None,
        truncated=len(str(material.text or "")) > classification.MAX_MATERIAL_CHARS,
        suggestion=suggestion,
    )
    try:
        result = brain_external_ingest.ingest_external_signal(
            context, payload, observed_at=material.changed_at
        )
    except (
        KnowledgeServiceError,
        KnowledgeAuthorizationError,
        brain_review.BrainReviewConflict,
    ) as exc:
        return _Proposal(
            outcome="rejected",
            reason=str(getattr(exc, "message", "") or exc)[:120],
        )
    status = str(result.get("status") or "")
    page_id = _as_uuid(result.get("page_id"))
    claim_id = _as_uuid(result.get("claim_id"))
    if status == "duplicate_skipped":
        # Identical content is already queued under this exact reference (the
        # crash window between a proposal and its receipt). Nothing new to
        # propose; make sure the supersession pointer is there.
        _ensure_supersession(
            context, page_id=page_id, accepted_id=accepted_id, using=using
        )
        return _Proposal(outcome="duplicate", page_id=page_id, claim_id=claim_id)
    return _Proposal(outcome="proposed", page_id=page_id, claim_id=claim_id)


def _record_receipt(
    context: KnowledgeRequestContext,
    snapshot: _Snapshot,
    material: Any,
    content_hash: str,
    proposal: _Proposal,
    suggestion: model_assist.Classification | None,
    using: str,
) -> None:
    """Store the provenance/idempotency row for this item version."""

    now = timezone.now()
    with transaction.atomic(using=using):
        _bind_scope(context, using)
        row = (
            _unscoped(SourceItemProposal)
            .using(using)
            .select_for_update()
            .filter(
                organization_id=context.organization_id,
                connection_id=snapshot.id,
                external_id=material.external_id,
            )
            .first()
        )
        rejected = "" if proposal.outcome != "rejected" else (proposal.reason or "rejected")
        engine = suggestion.engine if suggestion is not None else ""
        state = suggestion.state if suggestion is not None else ""
        reason = suggestion.reason if suggestion is not None else ""
        if row is None:
            _unscoped(SourceItemProposal).using(using).create(
                organization_id=context.organization_id,
                connection_id=snapshot.id,
                external_id=material.external_id,
                canonical_url=material.url,
                content_hash=content_hash,
                changed_at=material.changed_at,
                classification_engine=engine,
                model_state=state,
                model_reason=reason,
                page_id=proposal.page_id,
                claim_id=proposal.claim_id,
                proposal_count=0 if proposal.outcome == "rejected" else 1,
                first_proposed_at=now,
                rejected_reason=rejected,
            )
            return
        row.canonical_url = material.url
        row.content_hash = content_hash
        row.changed_at = material.changed_at
        row.classification_engine = engine
        row.model_state = state
        row.model_reason = reason
        row.page_id = proposal.page_id
        row.claim_id = proposal.claim_id
        if proposal.outcome == "proposed":
            row.proposal_count = int(row.proposal_count) + 1
        row.rejected_reason = rejected
        row.save(
            update_fields=[
                "canonical_url",
                "content_hash",
                "changed_at",
                "classification_engine",
                "model_state",
                "model_reason",
                "page_id",
                "claim_id",
                "proposal_count",
                "rejected_reason",
                "updated_at",
            ]
        )


# ---------------------------------------------------------------------------
# one page of items
# ---------------------------------------------------------------------------


def _organization_for(context: KnowledgeRequestContext, using: str) -> Any:
    """The tenant row the model providers are resolved from (never stored)."""

    from users.models import Organization

    return Organization.objects.using(using).filter(id=context.organization_id).first()


def _store_page(
    context: KnowledgeRequestContext,
    snapshot: _Snapshot,
    page: integration.BoundedPage,
    using: str,
    *,
    budget: model_assist.Budget,
) -> tuple[_PageCounts, model_assist.Budget]:
    """Propose every changed item on one page; report counts and any blocker."""

    counts = _PageCounts()
    if page.invalid_count:
        # Items the seam refused: they are material nobody can store, and moving
        # the cursor would step over them forever.
        counts.blocking = PAGE_INVALID_ITEMS
        counts.error = counts.error or PAGE_INVALID_ITEMS

    organization = None
    if snapshot.model_assisted and budget.available:
        organization = _organization_for(context, using)
        if organization is None:
            counts.error = counts.error or "organization_missing"

    for material in page.items:
        content_hash = _content_hash(material)
        receipt = _receipt(context, snapshot, material.external_id, using)
        if receipt is not None:
            if receipt.changed_at is not None and material.changed_at < receipt.changed_at:
                # An older version arriving after a newer one: ignore it rather
                # than revert content, receipt and supersession pointer.
                counts.stale += 1
                counts.skipped += 1
                continue
            if receipt.content_hash == content_hash:
                counts.unchanged += 1
                continue
        suggestion: model_assist.Classification | None = None
        if snapshot.model_assisted:
            if organization is None:
                suggestion = model_assist.Classification(engine="rules", state="budget")
            else:
                suggestion, budget = model_assist.classify(
                    organization=organization,
                    text=material.text,
                    title_hint=material.title,
                    consented=True,
                    budget=budget,
                )
            counts.model_state = _merge_state(counts.model_state, suggestion.state)
            if suggestion.reason and not counts.model_reason:
                counts.model_reason = suggestion.reason
        else:
            # Not opted in: say so explicitly instead of leaving the field blank,
            # which a client cannot tell apart from "we did not get that far".
            counts.model_state = _merge_state(counts.model_state, "not_requested")
        accepted_id = _accepted_claim_id(
            context, snapshot.id, snapshot.provider, material.external_id, using
        )
        try:
            proposal = _propose(
                context, snapshot, material, content_hash, accepted_id, suggestion, using
            )
        except Exception as exc:  # noqa: BLE001 - an unwritten item must block the cursor
            logger.warning(
                "connected source proposal failed: connection=%s item=%s reason=%s",
                snapshot.id,
                material.external_id[:120],
                type(exc).__name__,
            )
            counts.blocking = counts.blocking or PAGE_PROPOSAL_ERROR
            counts.error = counts.error or PAGE_PROPOSAL_ERROR
            continue
        _record_receipt(
            context, snapshot, material, content_hash, proposal, suggestion, using
        )
        if proposal.outcome == "proposed":
            counts.new += 1
            if not _ensure_supersession(
                context, page_id=proposal.page_id, accepted_id=accepted_id, using=using
            ):
                counts.error = "supersession_deferred"
        elif proposal.outcome == "duplicate":
            counts.unchanged += 1
        else:
            counts.skipped += 1
            counts.error = counts.error or "proposal_rejected"
    return counts, budget


_STATE_RANK = {
    "": 0,
    "not_requested": 1,
    "budget": 2,
    "refused_private": 3,
    "unavailable": 4,
    "used": 5,
}


def _merge_state(current: str, new: str) -> str:
    """The most informative model state seen in a page (used beats unavailable)."""

    if _STATE_RANK.get(new, 0) > _STATE_RANK.get(current, 0):
        return new
    return current


# ---------------------------------------------------------------------------
# the run
# ---------------------------------------------------------------------------


def _write_outcome(
    context: KnowledgeRequestContext,
    snapshot: _Snapshot,
    using: str,
    *,
    status: str,
    error: str,
    count: int | None = None,
    model_state: str = "",
    model_reason: str = "",
) -> bool:
    """Record a run outcome without touching the cursor.

    Fenced on ``enabled`` and the credential fingerprint only: a run that failed
    still owns its own status, but never writes for a connection another run has
    re-keyed or disabled. Returns whether anything was written.
    """

    with transaction.atomic(using=using):
        _bind_scope(context, using)
        row = (
            _unscoped(SourceConnection)
            .using(using)
            .select_for_update()
            .filter(organization_id=context.organization_id, id=snapshot.id)
            .first()
        )
        if row is None or not row.enabled:
            return False
        if row.token_fingerprint != snapshot.token_fingerprint:
            return False
        row.last_status = status
        row.last_error = str(error or "")[:500]
        fields = ["last_status", "last_error", "updated_at"]
        if count is not None:
            row.last_count = max(0, int(count))
            fields.append("last_count")
        if model_state:
            row.model_state = model_state[:16]
            row.model_reason = str(model_reason or "")[:120]
            fields.extend(["model_state", "model_reason"])
        row.save(update_fields=fields)
        return True


def _commit_progress(
    context: KnowledgeRequestContext,
    snapshot: _Snapshot,
    using: str,
    *,
    cursor: dict[str, Any],
    expected_cursor: dict[str, Any],
    count: int,
    status: str,
    error: str,
    model_state: str = "",
    model_reason: str = "",
) -> None:
    """Advance the checkpoint, fenced on the cursor this run last committed.

    The cursor, the status and the count are written by ONE statement in ONE
    transaction, so a reader can never see a cursor that moved while the status
    still claimed the previous run, or a count from a different run than the
    cursor it describes. The cursor moves only after the page's proposals are
    durable.
    """

    with transaction.atomic(using=using):
        _bind_scope(context, using)
        row = (
            _unscoped(SourceConnection)
            .using(using)
            .select_for_update()
            .filter(organization_id=context.organization_id, id=snapshot.id)
            .first()
        )
        if row is None or not row.enabled:
            raise SourceStateChanged("this source is no longer enabled")
        if row.token_fingerprint != snapshot.token_fingerprint:
            raise SourceStateChanged("this source's credential was replaced during the sync")
        if dict(row.cursor or {}) != dict(expected_cursor or {}):
            raise SourceStateChanged("another sync advanced this source during the run")
        row.cursor = dict(cursor or {})
        row.last_status = status
        row.last_count = max(0, int(count))
        row.last_error = str(error or "")[:500]
        row.last_synced_at = timezone.now()
        fields = [
            "cursor",
            "last_status",
            "last_count",
            "last_error",
            "last_synced_at",
            "updated_at",
        ]
        if model_state:
            row.model_state = model_state[:16]
            row.model_reason = str(model_reason or "")[:120]
            fields.extend(["model_state", "model_reason"])
        row.save(update_fields=fields)


def sync_connection(
    context: KnowledgeRequestContext,
    connection_id: Any,
    *,
    max_pages: int = MAX_PAGES_PER_SCHEDULED_RUN,
    model_budget: int = model_assist.MAX_MODEL_ITEMS_PER_SCHEDULED_RUN,
    using: str | None = None,
) -> SyncResult:
    """Pull at most ``max_pages`` bounded pages for one connection."""

    _validate_context(context, write=True)
    alias = using or current_tenant_db_alias()
    if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1:
        raise ValueError("max_pages must be a positive integer")
    if isinstance(model_budget, bool) or not isinstance(model_budget, int) or model_budget < 0:
        raise ValueError("model_budget must be a non-negative integer")
    snapshot = _snapshot(context, connection_id, alias)
    if snapshot is None:
        raise SourceNotFound("that source does not exist in this workspace")
    if not snapshot.enabled:
        raise SourceDisabled("this source is turned off; enable it before syncing")
    if not snapshot.share_with_workspace:
        raise SourceValidationError(
            "this source has no recorded consent to share its material with "
            "workspace review"
        )

    try:
        token = secrets.read(snapshot.token_ciphertext)
    except SourceCredentialError as exc:
        _write_outcome(
            context, snapshot, alias, status=SourceConnection.Status.FAILED, error=exc.code
        )
        return SyncResult(
            connection_id=str(snapshot.id), status=SourceConnection.Status.FAILED, error=exc.code
        )

    _write_outcome(
        context, snapshot, alias, status=SourceConnection.Status.RUNNING, error=""
    )

    cursor = dict(snapshot.cursor or {})
    pages = new = unchanged = skipped = 0
    has_more = False
    error = ""
    status = SourceConnection.Status.SUCCEEDED
    budget = model_assist.Budget(remaining=model_budget)
    model_state = ""
    model_reason = ""

    while pages < max_pages:
        try:
            _assert_current(context, snapshot, alias, expected_cursor=cursor)
            page = integration.pull_page(
                snapshot.provider, snapshot.locator, token, cursor
            )
        except SourceStateChanged:
            # Someone else owns this row now. Write nothing; report the truth.
            return SyncResult(
                connection_id=str(snapshot.id),
                status=SourceConnection.Status.PARTIAL,
                new_count=new,
                unchanged_count=unchanged,
                skipped_count=skipped,
                pages=pages,
                has_more=True,
                error="source_state_changed",
            )
        except SourceProviderError as exc:
            _write_outcome(
                context,
                snapshot,
                alias,
                status=SourceConnection.Status.FAILED,
                error=exc.code,
                count=new,
            )
            return SyncResult(
                connection_id=str(snapshot.id),
                status=SourceConnection.Status.FAILED,
                new_count=new,
                unchanged_count=unchanged,
                skipped_count=skipped,
                pages=pages,
                error=exc.code,
            )

        try:
            # The material is about to enter review: prove the workspace still
            # consents, and that no other run moved the row meanwhile.
            _assert_current(context, snapshot, alias, expected_cursor=cursor)
        except SourceStateChanged:
            return SyncResult(
                connection_id=str(snapshot.id),
                status=SourceConnection.Status.PARTIAL,
                new_count=new,
                unchanged_count=unchanged,
                skipped_count=skipped,
                pages=pages,
                has_more=True,
                error="source_state_changed",
            )

        counts, budget = _store_page(
            context, snapshot, page, alias, budget=budget
        )
        new += counts.new
        unchanged += counts.unchanged
        skipped += counts.skipped
        model_state = _merge_state(model_state, counts.model_state)
        if counts.model_reason and not model_reason:
            model_reason = counts.model_reason
        if counts.error:
            error = counts.error
        pages += 1
        has_more = page.has_more

        if counts.blocking:
            # Material nobody stored: the cursor does not move, so the next run
            # re-reads this page and retries the items that could not be stored.
            _write_outcome(
                context,
                snapshot,
                alias,
                status=SourceConnection.Status.PARTIAL,
                error=counts.blocking,
                count=new,
                model_state=model_state,
                model_reason=model_reason,
            )
            return SyncResult(
                connection_id=str(snapshot.id),
                status=SourceConnection.Status.PARTIAL,
                new_count=new,
                unchanged_count=unchanged,
                skipped_count=skipped,
                pages=pages,
                has_more=True,
                error=counts.blocking,
                model_state=model_state,
                model_reason=model_reason,
            )

        status = (
            SourceConnection.Status.PARTIAL
            if (has_more or error)
            else SourceConnection.Status.SUCCEEDED
        )
        expected_cursor = cursor
        cursor = dict(page.cursor)
        try:
            _commit_progress(
                context,
                snapshot,
                alias,
                cursor=cursor,
                expected_cursor=expected_cursor,
                count=new,
                status=status,
                error=error,
                model_state=model_state,
                model_reason=model_reason,
            )
        except SourceStateChanged:
            return SyncResult(
                connection_id=str(snapshot.id),
                status=SourceConnection.Status.PARTIAL,
                new_count=new,
                unchanged_count=unchanged,
                skipped_count=skipped,
                pages=pages,
                has_more=True,
                error="source_state_changed",
            )
        if not has_more:
            break
    else:
        # The page budget ran out with the provider still holding more. The
        # stored cursor is the continuation; say so instead of pretending done.
        status = SourceConnection.Status.PARTIAL
        if not error:
            error = "continuation"
        _write_outcome(
            context,
            snapshot,
            alias,
            status=status,
            error=error,
            count=new,
            model_state=model_state,
            model_reason=model_reason,
        )

    return SyncResult(
        connection_id=str(snapshot.id),
        status=status,
        new_count=new,
        unchanged_count=unchanged,
        skipped_count=skipped,
        pages=pages,
        has_more=has_more,
        error=error,
        model_state=model_state,
        model_reason=model_reason,
    )


def sync_organization_connections(
    context: KnowledgeRequestContext,
    *,
    max_pages: int = MAX_PAGES_PER_SCHEDULED_RUN,
    model_budget: int = model_assist.MAX_MODEL_ITEMS_PER_SCHEDULED_RUN,
    max_connections: int = MAX_CONNECTIONS_PER_SCHEDULED_RUN,
    using: str | None = None,
) -> dict[str, Any]:
    """Sync every enabled connection of one organization, bounded and isolated.

    One connection's failure is a recorded result for that connection, never an
    abort for the tenant's other sources: the whole point of per-connection status
    is that one broken provider does not silently stop the rest.

    Ordering is the anti-starvation rule. A plain ``ORDER BY created_at LIMIT n``
    permanently starves every connection after the n-th, because the first n are
    always picked first. Candidates are ordered by ``last_synced_at`` with never
    synced first, then by ``created_at`` — so a connection that failed still moves
    to the back of the queue (its ``last_synced_at`` is stamped by the failed
    commit or outcome), and every enabled connection is reached in turn.
    """

    _validate_context(context, write=True)
    alias = using or current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_scope(context, alias)
        connection_ids = list(
            _unscoped(SourceConnection)
            .using(alias)
            .filter(
                organization_id=context.organization_id,
                enabled=True,
                share_with_workspace=True,
            )
            .order_by(F("last_synced_at").asc(nulls_first=True), "created_at")
            .values_list("id", flat=True)[: max(1, int(max_connections))]
        )

    results: list[dict[str, Any]] = []
    for connection_id in connection_ids:
        try:
            result = sync_connection(
                context,
                connection_id,
                max_pages=max_pages,
                model_budget=model_budget,
                using=alias,
            )
        except SourceError as exc:
            # Refusals with no status of their own (disabled between the listing
            # and the pull, or a scoped read) are reported per connection.
            results.append(
                {
                    "connection_id": str(connection_id),
                    "status": SourceConnection.Status.FAILED,
                    "error": type(exc).__name__,
                    "new_count": 0,
                }
            )
            continue
        results.append(
            {
                "connection_id": str(connection_id),
                "status": result.status,
                "error": result.error,
                "new_count": result.new_count,
                "pages": result.pages,
                "has_more": result.has_more,
                "model_state": result.model_state,
            }
        )
    return {
        "connections": len(results),
        "proposed": sum(entry["new_count"] for entry in results),
        "failed": sum(
            1 for entry in results if entry["status"] == SourceConnection.Status.FAILED
        ),
        "partial": sum(
            1 for entry in results if entry["status"] == SourceConnection.Status.PARTIAL
        ),
        "results": results,
    }


def _as_uuid(value: object) -> uuid.UUID | None:
    if value in (None, ""):
        return None
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


__all__ = [
    "MAX_CONNECTIONS_PER_SCHEDULED_RUN",
    "MAX_PAGES_PER_INTERACTIVE_RUN",
    "MAX_PAGES_PER_SCHEDULED_RUN",
    "PAGE_INVALID_ITEMS",
    "PAGE_PROPOSAL_ERROR",
    "SyncResult",
    "sync_connection",
    "sync_organization_connections",
]
