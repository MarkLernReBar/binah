"""Reader, address, history and immutable-event orchestration over verified sources."""

from __future__ import annotations

import sys
import time
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, replace

from django.db import transaction
from django.db.models import F
from pydantic import Field
from rest_framework.renderers import JSONRenderer

from . import _wiki_page_trace as page_trace
from . import wiki_catalog_contracts as wire
from ._wiki_catalog_deadline import (
    ChangesDeadline,
    ChangesDeadlineExceeded,
    ChangesWorkYield,
    changes_deadline,
)
from ._wiki_catalog_documents import document_root, root, verify_document
from ._wiki_catalog_event_metadata import event_is_current, recorded_event_title
from ._wiki_catalog_identity_refs import (
    MAX_RESPONSE_BYTES,
    IdentityFormat,
    identity_scope,
    public_key,
    semantic_key,
)
from ._wiki_catalog_identity_refs import (
    identity_format as current_identity_format,
)
from ._wiki_catalog_sources import (
    Budget,
    CatalogChanged,
    ClaimProgress,
    DeliveryProgress,
    PrivateState,
    Progress,
    Selector,
    VerificationProgress,
    VerifiedPage,
    article_rows,
    claim_fingerprint,
    claim_metadata,
    collection_state,
    digest,
    earlier,
    fingerprint,
    identity_rows,
    load_state,
    read_leg,
    require_fresh,
    save_state,
    scalar,
    scoped,
    verify_claim,
)
from ._wiki_catalog_windows import (
    native_compare,
    native_lineage,
    read_content_window,
    verify_page,
)
from ._wiki_changes_trace import attempt, current_trace, request_trace
from .models import BrainPage, BrainPageRevision, KnowledgeRevision
from .object_types import load_organization_labels
from .services import (
    KnowledgeAuthorizationError,
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _create_receipt,
)
from .wiki import _slug_hash
from .wiki_articles import READ_OPERATION, canonical_slug
from .wiki_catalog import (
    CATALOG_ANSWER_SECONDS,
    CATALOG_SCAN_SECONDS,
    CATALOG_UNIT_SECONDS,
    AcceptedEventProgress,
    Event,
    EventState,
    accepted_event_step,
    accessible_root,
    authorized_library_empty,
    derived_window,
    event_candidate,
    library_physical_guard,
    next_legacy_identity,
    verified_entry,
    verify_derived,
)
from .wiki_catalog_links import BoundWindow, binding_for, compose_links, fields_for


def action_descriptors(
    context: KnowledgeRequestContext,
    page: VerifiedPage,
    displayed: wire.RevisionRef,
    *,
    can_edit: bool,
    can_restore_native: bool,
) -> list[wire.OwnerAction]:
    base = page.current_revision
    if isinstance(base, wire.ArticleRevision):
        receipt = _create_receipt(
            replace(context, request_id=f"wiki-catalog-owner:{uuid.uuid4()}"),
            operation=READ_OPERATION,
            object_count=1,
            target_revision_id=page.current_id,
        )
        article_actions: tuple[wire.OwnerActionKind, ...] = ("article_edit", "article_restore")
        return [
            wire.OwnerAction(
                action=action,
                owner="wiki_articles",
                target=base if action == "article_edit" else displayed,
                base=base,
                owner_receipt=str(receipt.id),
                availability="available" if action == "article_edit" and can_edit else "disabled",
                reason=(
                    None
                    if action == "article_edit" and can_edit
                    else (
                        "unsupported_owner"
                        if action == "article_restore"
                        else "permission_required"
                    )
                ),
                concurrency="server_expected_revision",
            )
            for action in article_actions
        ]
    if isinstance(displayed, wire.AcceptedClaim):
        return [
            wire.OwnerAction(
                action="canonical_correction",
                owner="accepted_knowledge",
                target=displayed,
                base=base,
                owner_receipt=None,
                availability="available" if can_edit else "disabled",
                reason=None if can_edit else "permission_required",
                concurrency="owner_request_only",
            )
        ]
    if isinstance(displayed, wire.NativeRevision):
        return [
            wire.OwnerAction(
                action="native_restore",
                owner="brain",
                target=displayed,
                base=base,
                owner_receipt=None,
                availability="available" if can_restore_native else "disabled",
                reason=None if can_restore_native else "permission_required",
                concurrency="owner_latest_at_execution",
            )
        ]
    if isinstance(displayed, wire.DocumentRevision):
        return [
            wire.OwnerAction(
                action="document_open",
                owner="playbook",
                target=displayed,
                base=base,
                owner_receipt=None,
                availability="disabled",
                reason="unsupported_owner",
                concurrency="read_only",
            )
        ]
    return []


def history_scope(page: VerifiedPage) -> wire.HistoryScope:
    if page.authority == "native_brain":
        return (
            "unavailable"
            if isinstance(page.current_revision, wire.NativeUnversioned)
            and page.current_revision.reason == "immutable_revision_not_recorded"
            else "whole_native_page"
        )
    scopes: dict[wire.AuthorityKind, wire.HistoryScope] = {
        "accepted_claims": "claim_projection",
        "authored_article": "article",
        "governed_document": "document",
        "derived_view": "unavailable",
    }
    return scopes[page.authority]


def page_still_readable(context: KnowledgeRequestContext, page: VerifiedPage) -> None:
    """Point-read re-check of the addressed page at the moment it is returned.

    The read records the whole-library fingerprint it started from and
    ``load_state`` re-validates it on the next request and on the links read of
    this state, so a library-wide change is refused at the next use. This is
    the page-scoped half that still has to happen now: the verified root must
    still resolve for this caller (its projection still current, granted, and
    not retracted or invalidated). It costs one point read per authority
    instead of nineteen whole-table aggregates.
    """
    if page.authority in ("accepted_claims", "derived_view"):
        if claim_metadata(context, page.root_id) is None:
            raise KnowledgeNotFound("Page unavailable")
    else:
        root(context, page.selector)


def read_page(
    context: KnowledgeRequestContext,
    key: str,
    *,
    revision: wire.RevisionRef | None = None,
    expected_token: str | None = None,
    cursor: str | None = None,
    can_edit: bool = False,
    can_restore_native: bool = False,
    identity_format: IdentityFormat | None = None,
) -> wire.ReaderResult:
    # Verification is this read's only existence and visibility check. Every
    # verifier below resolves the same selector and raises ``KnowledgeNotFound``
    # when the addressed page is absent or unreadable, so a separate
    # ``accessible_root`` probe here and before the return would repeat the
    # derived-key scan the reader already runs -- and that scan evaluates the
    # key annotation over every accepted revision, so it costs the whole
    # library per call. A page read must cost its own page, not the library:
    # on a 400-account library, five paired reads put those two statements at
    # 70% of the read's database time (median 0.650 s per read with them,
    # 0.183 s without, and 0.154 s once the second whole-library hash below is
    # gone too; 93 -> 73 statements).
    #
    # For the same reason the request hashes the library once, not twice. The
    # whole-library fingerprint below is what the private state records, and
    # ``load_state`` re-validates it on every continuation and every links read
    # of that state, so a library-wide change still fails closed at the next
    # use of this response. What this read owes at the point it returns is that
    # the page it addressed is still present and visible: ``page_still_readable``
    # answers that in two point reads. Re-hashing nineteen whole tables at the
    # end of the same request bought only a this-response refusal instead of a
    # next-use one, and made the read scale with the library rather than with
    # the page.
    with ExitStack() as stack:
        try:
            page_trace.begin("read_leg")
            stack.enter_context(read_leg(context))
            page_trace.begin("identity")
            stack.enter_context(
                identity_scope(
                    context, identity_format, selectors=[key], token=cursor or expected_token
                )
            )
            key = semantic_key(context, key)
            page_trace.begin("open_guard")
            guard = library_physical_guard(context)
            page_trace.begin("open_fingerprint")
            fp = fingerprint(context)
            page_trace.begin("restore")
            selector = Selector(page_key=key, revision=revision)
            qh = digest(selector.model_dump(mode="json"))
            if cursor and key.startswith("article:"):
                # An authored article is a single source, so its retention passing
                # means the page is gone, not that the read is stale. Resolve that
                # before the state gates below, which would otherwise answer a
                # time-only expiry as ``CatalogChanged`` and send the reader to
                # refresh a page that no longer exists. This is the article
                # branch's own check -- ``live_sources`` excludes expired,
                # deleted and tombstoned objects and is scoped to the addressed
                # source ref -- not the derived-key scan over every accepted
                # revision that this read no longer runs.
                if not article_rows(context).filter(knowledge_object__source_ref=key[8:]).exists():
                    raise KnowledgeNotFound("Page unavailable")
            previous = (
                load_state(context, cursor, operation="page", query_hash=qh, current_fingerprint=fp)
                if cursor
                else None
            )
            if previous and (
                previous.physical_guard != guard
                or expected_token != (previous.previous_token or cursor)
            ):
                raise CatalogChanged("Page changed; refresh body and links")
            progress = (
                previous.reader
                if previous and previous.reader
                else VerificationProgress(selector=selector)
            )
            budget = Budget()
            private = PrivateState(
                operation="page",
                query_hash=qh,
                grants_hash=digest(sorted(context.access_grants)),
                fingerprint=fp,
                physical_guard=guard,
            )
            page_trace.begin("verify")
            if isinstance(progress, VerificationProgress):
                verifier = (
                    verify_derived
                    if key.startswith(("claim_type:", "object_type:"))
                    else verify_page
                )
                page = verifier(context, progress, budget)
                private.recheck_after = page.recheck_after if page else progress.recheck_after
                if page is not None:
                    progress = DeliveryProgress(verified=page)
            if (
                isinstance(progress, VerificationProgress)
                or budget.rows < 8
                or budget.text_bytes < 6
            ):
                page_trace.begin("save")
                private.reader = progress
                if library_physical_guard(context) != guard:
                    raise CatalogChanged("Page changed; refresh the read")
                token, _ = save_state(context, private)
                return wire.ReaderPending(next_cursor=token, scope_token=token)
            page_trace.begin("materialize")
            start = progress.model_copy(deep=True)
            materializer = (
                derived_window
                if progress.verified.authority == "derived_view"
                else read_content_window
            )
            material = materializer(context, progress, budget)
            page = progress.verified
            binding = binding_for(
                material, page, index=start.window_index, fingerprint_value=page.composition_hash
            )
            source = BoundWindow(page, material, start, binding)
            private.link_fields = fields_for(source)
            private.reader, private.binding, private.recheck_after = (
                start,
                binding,
                page.recheck_after,
            )
            page_trace.begin("save")
            token, _ = save_state(context, private, count=1)
            state = wire.PageReadState(
                **binding.model_dump(),
                scope_token=token,
                library_fingerprint=page.composition_hash,
                observed_at=private.observed_at,
            )
            page_trace.begin("present")
            entry = verified_entry(
                context, page, vocabulary=load_organization_labels(context.organization_id)
            ).model_copy(update={"revision": material.displayed_revision})
            actions = action_descriptors(
                context,
                page,
                material.displayed_revision,
                can_edit=can_edit,
                can_restore_native=can_restore_native,
            )
            previous_revision = immediate_predecessor(
                context, page.page_key, material.displayed_revision
            )

            def response(links: wire.LinkPage, next_cursor: str | None) -> wire.ReaderPage:
                return wire.ReaderPage(
                    entry=entry,
                    content=material.content,
                    properties=material.properties,
                    content_window=wire.ContentWindow(
                        index=start.window_index,
                        complete=material.complete,
                        next_cursor=next_cursor,
                    ),
                    links=links,
                    actions=actions,
                    alias_from=page.alias_from,
                    mode="current" if binding.temporal_basis == "current_library" else "historical",
                    displayed_revision=binding.displayed_revision,
                    current_revision=binding.current_revision,
                    previous_revision=previous_revision,
                    history_scope=history_scope(page),
                    read_state=state,
                )

            # Measure the whole rendered body before admitting embedded links. Reserve
            # the maximum *validated* token length for both possible continuations.
            empty_links = wire.LinkPage(
                links=[],
                read_state=state,
                pagination=wire.CatalogPagination(limit=100, next_cursor="x" * 512, complete=False),
                truncated=True,
                visible_count=0,
                direction="outgoing",
                history_availability="available",
            )
            reserved = response(empty_links, None if material.complete else "x" * 512)
            remaining = MAX_RESPONSE_BYTES - len(
                JSONRenderer().render(reserved.model_dump(mode="json"))
            )
            if remaining < 0:
                raise RuntimeError("Catalog content metadata exceeded the response envelope")
            budget.response_bytes = min(budget.response_bytes, remaining)
            page_trace.begin("links")
            links, link_expiry = compose_links(
                context,
                source,
                state,
                budget,
                private_fingerprint=fp,
            )
            next_cursor = None
            if not material.complete:
                page_trace.begin("continuation_save")
                progress.window_index += 1
                continuation = private.model_copy(
                    update={"reader": progress, "previous_token": token, "binding": None}
                )
                next_cursor, _ = save_state(context, continuation)
            page_trace.begin("close")
            result = response(links, next_cursor)
            page_still_readable(context, page)
            if library_physical_guard(context) != guard:
                raise CatalogChanged("Page changed; refresh body and links")
            require_fresh(earlier(page.recheck_after, link_expiry))
            if len(JSONRenderer().render(result.model_dump(mode="json"))) > MAX_RESPONSE_BYTES:
                raise RuntimeError("Catalog response admission accounting diverged")
            return result
        finally:
            page_trace.begin("cleanup", interrupted=sys.exc_info()[0] is not None)


def resolve(
    context: KnowledgeRequestContext,
    address: str,
    *,
    address_kind: str = "page_key",
    cursor: str | None = None,
    identity_format: IdentityFormat | None = None,
) -> wire.Resolution:
    if (
        not address
        or len(address) > 700
        or address_kind not in ("page_key", "wiki_subject", "claim_revision", "brain_slug")
    ):
        raise KnowledgeServiceError("Invalid address")
    with (
        read_leg(context),
        identity_scope(context, identity_format, selectors=[address], token=cursor),
    ):
        # ADR 0018: a claim resolve is guarded by that claim's own rows. Another write in
        # a busy library must not void an open citation between its continuations.
        claim = uuid.UUID(address) if address_kind == "claim_revision" else None
        current_guard = (
            (lambda: claim_fingerprint(context, claim))
            if claim is not None
            else (lambda: fingerprint(context))
        )
        fp, guard, qh = (
            current_guard(),
            library_physical_guard(context),
            digest([address_kind, address]),
        )
        previous = (
            load_state(context, cursor, operation="resolve", query_hash=qh, current_fingerprint=fp)
            if cursor
            else None
        )
        if previous and previous.physical_guard != guard:
            raise CatalogChanged("Library changed; refresh the read")
        progress = previous.progress if previous and previous.progress else Progress()
        key, requested, focus = semantic_key(context, address), None, None
        budget = Budget()
        if claim is not None:
            identity = claim
            meta = claim_metadata(context, identity, historical=True)
            if meta is None:
                raise KnowledgeNotFound("Page unavailable")
            key = (
                identity_rows(context)
                .filter(projection_id=meta.projection_id)
                .values_list("_key", flat=True)
                .first()
            )
            requested = focus = wire.AcceptedClaim(revision_id=identity)
        elif address_kind == "brain_slug":
            identity = (
                scoped(BrainPage, context)
                .filter(slug=address, status="accepted")
                .values_list("id", flat=True)
                .first()
            )
            if identity is None:
                raise KnowledgeNotFound("Page unavailable")
            key = f"brain:{identity}"
        elif address_kind == "wiki_subject" and not address.startswith(
            (
                "article:",
                "entity:",
                "brain:",
                "playbook:",
                "motion_brief:",
                "claim_type:",
                "object_type:",
            )
        ):
            article = (
                article_rows(context)
                .filter(knowledge_object__source_ref=canonical_slug(address))
                .exists()
            )
            if article:
                key = "article:" + canonical_slug(address)
            else:
                suffix_base = address.rsplit("-h", 1)[0]
                while budget.take(3):
                    candidate = next_legacy_identity(context, progress)
                    if candidate is None:
                        break
                    candidate_key, slug = candidate
                    if address == slug:
                        progress.key = (
                            min(progress.key, candidate_key) if progress.key else candidate_key
                        )
                    if slug == suffix_base:
                        progress.match_field = (
                            min(progress.match_field, candidate_key)
                            if progress.match_field
                            else candidate_key
                        )
                        if address == f"{slug}-h{_slug_hash(candidate_key)}":
                            progress.match_id = candidate_key
                if progress.phase < 5:
                    token, _ = save_state(
                        context,
                        PrivateState(
                            operation="resolve",
                            query_hash=qh,
                            grants_hash=digest(sorted(context.access_grants)),
                            fingerprint=fp,
                            physical_guard=guard,
                            progress=progress,
                        ),
                    )
                    return wire.Incomplete(next_cursor=token, scope_token=token)
                key = progress.key or (
                    progress.match_id if progress.match_id != progress.match_field else ""
                )
                if not key:
                    from ._wiki_catalog_documents import native_library

                    native_id = (
                        native_library(context)
                        .filter(slug=canonical_slug(address))
                        .values_list("id", flat=True)
                        .first()
                    )
                    if native_id is not None:
                        key = f"brain:{native_id}"
                if not key:
                    raise KnowledgeNotFound("Page unavailable")
        progress.reader = progress.reader or VerificationProgress(
            selector=Selector(page_key=key, revision=requested)
        )
        verifier = (
            verify_derived if key.startswith(("claim_type:", "object_type:")) else verify_page
        )
        if not isinstance(progress.reader, VerificationProgress):
            raise KnowledgeNotFound("Page unavailable")
        page = verifier(context, progress.reader, budget)
        if page is None:
            token, _ = save_state(
                context,
                PrivateState(
                    operation="resolve",
                    query_hash=qh,
                    grants_hash=digest(sorted(context.access_grants)),
                    fingerprint=fp,
                    physical_guard=guard,
                    progress=progress,
                ),
            )
            return wire.Incomplete(next_cursor=token, scope_token=token)
        if current_guard() != fp or library_physical_guard(context) != guard:
            raise CatalogChanged("Library changed; refresh the read")
        token, _ = save_state(
            context,
            PrivateState(
                operation="resolve",
                query_hash=qh,
                grants_hash=digest(sorted(context.access_grants)),
                fingerprint=fp,
                physical_guard=guard,
                recheck_after=page.recheck_after,
            ),
        )
        return wire.Resolved(
            page_key=public_key(page.page_key, page.root_id),
            alias_from=address if address != public_key(page.page_key, page.root_id) else None,
            focus_claim=focus,
            requested_revision=requested,
            current_revision=page.current_revision,
            read_state=collection_state(token, page.composition_hash, "resolve", qh),
        )


def event_visible(
    context: KnowledgeRequestContext, event: Event, state: EventState, budget: Budget
) -> bool | None:
    if event.rank == 0:
        attempt(0, "claim")
        state.claim = state.claim or ClaimProgress(revision_id=event.id, historical=True)
        visible, expiry = verify_claim(context, state.claim, budget)
        state.recheck_after = earlier(state.recheck_after, expiry)
        if visible and current_identity_format() == "reference.v1":
            state.verification = state.verification or VerificationProgress(
                selector=Selector(page_key=event.page_key)
            )
            try:
                attempt(event.rank, state.verification.stage)
                page = verify_page(context, state.verification, budget)
            except KnowledgeNotFound:
                return False
            if page is None:
                return None
            event.canonical_address = public_key(page.page_key, page.root_id)
            state.recheck_after = earlier(state.recheck_after, page.recheck_after)
        return visible
    if event.rank == 2 and state.native_page == event.page_key:
        event.is_current = state.native_current == event.id
        return True
    state.verification = state.verification or VerificationProgress(
        selector=Selector(page_key=event.page_key, revision=event.revision)
    )
    if event.rank == 1 or event.rank > 2:
        try:
            verifier = verify_page if event.rank == 1 else verify_document
            attempt(event.rank, state.verification.stage)
            page = verifier(context, state.verification, budget)
            state.recheck_after = earlier(
                state.recheck_after,
                page.recheck_after if page else state.verification.recheck_after,
            )
            return page is not None or None
        except KnowledgeNotFound:
            return False
    try:
        attempt(event.rank, state.verification.stage)
        info = root(context, state.verification.selector)
        if state.verification.stage in ("members", "claims", "histories") and not native_lineage(
            context, info, state.verification, budget
        ):
            return None
        if info.source_projection_id or state.verification.source_id:
            return False
        attempt(event.rank, state.verification.stage)
        if not native_compare(context, info, state.verification, budget):
            return None
        state.native_page = event.page_key
        state.native_current = (
            state.verification.latest_id if state.verification.comparison_equal else None
        )
        event.is_current = state.native_current == event.id
        return True
    except KnowledgeNotFound:
        return False


def immediate_predecessor(
    context: KnowledgeRequestContext, key: str, reference: wire.RevisionRef
) -> wire.RevisionRef | None:
    if isinstance(reference, wire.AcceptedClaim):
        current = claim_metadata(context, reference.revision_id, historical=True)
        previous = (
            claim_metadata(context, current.supersedes_revision_id, historical=True)
            if current and current.supersedes_revision_id
            else None
        )
        return (
            wire.AcceptedClaim(revision_id=previous.id)
            if previous and current and previous.projection_id == current.projection_id
            else None
        )
    if isinstance(reference, wire.ArticleRevision):
        selected = (
            scoped(KnowledgeRevision, context)
            .filter(
                knowledge_object__source_ref=key[8:],
                knowledge_object__organization_id=context.organization_id,
                revision_number=reference.revision_number,
            )
            .values("knowledge_object_id", "supersedes_revision_id")
            .first()
        )
        previous = (
            scoped(KnowledgeRevision, context)
            .filter(
                id=selected["supersedes_revision_id"],
                knowledge_object_id=selected["knowledge_object_id"],
            )
            .values_list("revision_number", flat=True)
            .first()
            if selected
            else None
        )
        return wire.ArticleRevision(subject_key=key, revision_number=previous) if previous else None
    if isinstance(reference, wire.NativeRevision):
        identity = (
            scoped(BrainPageRevision, context)
            .filter(page_id=reference.page_id, version=reference.version - 1)
            .values_list("id", flat=True)
            .first()
        )
        return (
            wire.NativeRevision(
                page_id=reference.page_id, revision_id=identity, version=reference.version - 1
            )
            if identity
            else None
        )
    if isinstance(reference, wire.DocumentRevision) and reference.revision > 1:
        document_previous = reference.model_copy(update={"revision": reference.revision - 1})
        try:
            document_root(
                context, Selector(page_key=key, revision=document_previous), selected=True
            )
        except KnowledgeNotFound:
            return None
        return document_previous
    return None


def change_entry(
    context: KnowledgeRequestContext,
    item: Event,
    preview: wire.RecordedReasonPreview | None,
    title: str | None,
) -> wire.RecentChange:
    return wire.RecentChange(
        page_key=item.canonical_address or item.page_key,
        page_title=title,
        authority_kind=(
            "accepted_claims",
            "authored_article",
            "native_brain",
            "governed_document",
            "governed_document",
        )[item.rank],
        revision=item.revision,
        previous_revision=immediate_predecessor(context, item.page_key, item.revision),
        change=(
            "accepted_revision",
            "article_saved",
            item.native_change,
            "document_revised",
            "document_revised",
        )[item.rank],
        changed_at=item.created_at,
        actor=item.actor,
        reason_preview=preview,
    )


def history_entry(
    context: KnowledgeRequestContext, item: Event, preview: wire.RecordedReasonPreview | None
) -> wire.RevisionSummary:
    return wire.RevisionSummary(
        revision=item.revision,
        previous_revision=immediate_predecessor(context, item.page_key, item.revision),
        created_at=item.created_at,
        actor=item.actor,
        reason_preview=preview,
        is_current=event_is_current(context, item),
    )


def event_window(
    context: KnowledgeRequestContext,
    state: EventState,
    limit: int,
    *,
    key: str | None = None,
    claim_id: uuid.UUID | None = None,
) -> tuple[list[wire.RecentChange | wire.RevisionSummary], bool]:
    budget = Budget()
    events: list[wire.RecentChange | wire.RevisionSummary] = []
    if key and key.startswith(("claim_type:", "object_type:")):
        return events, True
    ranks = (
        range(5)
        if key is None
        else [
            (
                0
                if key.startswith("entity:")
                else (
                    1
                    if key.startswith("article:")
                    else 2 if key.startswith("brain:") else 3 if key.startswith("playbook:") else 4
                )
            )
        ]
    )
    while budget.rows > 8 and len(events) < limit:
        if state.active is None:
            candidates = [
                event_candidate(
                    context,
                    rank,
                    after_time=state.after_time,
                    after_rank=state.after_rank,
                    after_id=state.after_id,
                    key=key,
                    claim_id=claim_id,
                )
                for rank in ranks
            ]
            available = [item for item in candidates if item is not None]
            budget.take(len(ranks))
            if not available:
                return events, True
            state.active = min(
                available, key=lambda item: (-item.created_at.timestamp(), item.rank, str(item.id))
            )
        visible = event_visible(context, state.active, state, budget)
        if visible is None:
            return events, False
        if visible:
            preview = None
            if state.active.rank == 2:
                native_ref = wire.NativeRevision.model_validate(state.active.revision.model_dump())
                value = scalar(
                    scoped(BrainPageRevision, context).filter(
                        id=state.active.id, page_id=native_ref.page_id
                    ),
                    F("reason"),
                    0,
                    budget,
                    maximum=2000,
                )
                if value is None:
                    return events, False
                if value.total:
                    preview = wire.RecordedReasonPreview(
                        text=value.fragment, complete=len(value.fragment) == value.total
                    )
            title = None
            if state.operation == "changes":
                if budget.text_bytes < 2040 or not budget.take():
                    return events, False
                title = recorded_event_title(context, state.active, budget)
            rendered = (
                change_entry(context, state.active, preview, title)
                if state.operation == "changes"
                else history_entry(context, state.active, preview)
            )
            if not budget.admit(rendered):
                return events, False
            events.append(rendered)
        state.after_time, state.after_rank, state.after_id = (
            state.active.created_at,
            state.active.rank,
            state.active.id,
        )
        state.active, state.verification, state.claim = None, None, None
    return events, False


class ChangesState(EventState):
    heads: list[Event | None] = Field(default_factory=lambda: [None] * 5, min_length=5, max_length=5)
    head_ready: list[bool] = Field(default_factory=lambda: [False] * 5, min_length=5, max_length=5)
    accepted_candidate: AcceptedEventProgress = Field(default_factory=AcceptedEventProgress)
    event_verified: bool = False
    # Cumulative across this chain; a page reports the difference it scanned. They
    # are private metadata, so a continuation can prove what the whole chain saw.
    scanned_events: int = 0
    authorized_events: int = 0


@dataclass(frozen=True)
class ChangesStep:
    entry: wire.RecentChange | None = None
    complete: bool = False
    paused: bool = False


def advance_change(state: ChangesState) -> None:
    event = state.active
    if event is None:
        raise CatalogChanged("Missing active change")
    state.after_time, state.after_rank, state.after_id = event.created_at, event.rank, event.id
    state.heads[event.rank], state.head_ready[event.rank] = None, False
    if event.rank == 0:
        state.accepted_candidate = AcceptedEventProgress()
    state.active, state.verification, state.claim = None, None, None
    state.event_verified = False


def changes_step(
    context: KnowledgeRequestContext, state: ChangesState, budget: Budget
) -> ChangesStep:
    """One checkpoint unit. Callers publish its copied state only after success."""
    if state.active is None:
        for rank, ready in enumerate(state.head_ready):
            if ready:
                continue
            budget.take()
            attempt(rank, state.accepted_candidate.stage if rank == 0 else "head")
            if rank == 0:
                candidate = accepted_event_step(context, state, state.accepted_candidate)
                if candidate.ready:
                    state.heads[rank], state.head_ready[rank] = candidate.event, True
            else:
                state.heads[rank] = event_candidate(
                    context, rank, after_time=state.after_time,
                    after_rank=state.after_rank, after_id=state.after_id,
                )
                state.head_ready[rank] = True
            return ChangesStep()
        attempt(None, "select")
        available = [head for head in state.heads if head is not None]
        if not available:
            return ChangesStep(complete=True)
        state.active = min(
            available, key=lambda item: (-item.created_at.timestamp(), item.rank, str(item.id))
        ).model_copy(deep=True)
        state.scanned_events += 1
        return ChangesStep()
    if not state.event_verified:
        attempt(state.active.rank, "visibility")
        visible = event_visible(context, state.active, state, budget)
        if visible is None:
            return ChangesStep()
        if not visible:
            advance_change(state)
        else:
            state.event_verified = True
            state.authorized_events += 1
        return ChangesStep()
    preview = None
    attempt(state.active.rank, "render")
    if state.active.rank == 2:
        native_ref = wire.NativeRevision.model_validate(state.active.revision.model_dump())
        value = scalar(
            scoped(BrainPageRevision, context).filter(id=state.active.id, page_id=native_ref.page_id),
            F("reason"), 0, budget, maximum=2000,
        )
        if value is None:
            return ChangesStep(paused=True)
        if value.total:
            preview = wire.RecordedReasonPreview(
                text=value.fragment, complete=len(value.fragment) == value.total
            )
    if budget.text_bytes < 2040 or not budget.take():
        return ChangesStep(paused=True)
    title = recorded_event_title(context, state.active, budget)
    entry = change_entry(context, state.active, preview, title)
    advance_change(state)
    return ChangesStep(entry=entry)


def changes_position(state: ChangesState) -> str:
    """Where the next request would start, which is what a cursor is worth.

    The token cannot answer this. ``save_state`` mints a fresh receipt for every
    answer, so an answer that recorded nothing still returns a token that differs
    from the one it was given, and a reader watching tokens sees progress where
    there is none. This signature is the position itself: equal signatures mean
    the next click re-runs the work this one already failed to finish.

    Every logical field counts, including the verification and claim checkpoints:
    advancing those is real progress a continuation resumes instead of repeating.
    The envelope is excluded because ``save_state`` refreshes it on every answer
    (``observed_at``, ``recheck_after``, a fresh receipt), so counting it would
    report progress that did not happen. The field set is the one
    ``_wiki_changes_trace.LogicalProjection`` already projects as this request's
    logical state, so the product decision and the trace agree on what moved.
    """
    envelope = {
        "identity_format",
        "chain_deadline",
        "observed_at",
        "operation",
        "query_hash",
        "grants_hash",
        "fingerprint",
        "physical_guard",
        "recheck_after",
        "progress",
        "facet_progress",
        "reader",
        "binding",
        "previous_token",
        "link_fields",
    }
    return digest(
        [
            "changes.position.v1",
            {
                name: value
                for name, value in state.model_dump(mode="json").items()
                if name not in envelope
            },
        ]
    )


def changes_window(
    context: KnowledgeRequestContext,
    state: ChangesState,
    limit: int,
    deadline: ChangesDeadline,
    work_end: float,
    *,
    continuing: bool = False,
) -> tuple[list[wire.RecentChange], bool, ChangesState, wire.ChangesScan]:
    budget = Budget()
    changes: list[wire.RecentChange] = []
    observer = current_trace()
    if observer is not None:
        observer.work_entry(work_end)
    start_scanned, start_authorized = state.scanned_events, state.authorized_events
    loaded_position = changes_position(state)

    def scan(stop: wire.ChangesStop, ledger_exhausted: bool) -> wire.ChangesScan:
        return wire.ChangesScan(
            scanned_events=state.scanned_events - start_scanned,
            authorized_events=state.authorized_events - start_authorized,
            ledger_exhausted=ledger_exhausted,
            advanced=changes_position(state) != loaded_position,
            stop=stop,
        )

    def found_nothing_authorized() -> bool:
        """This answer examined events, rejected all of them, and none is in flight.

        A continuation is only ever returned when it can advance: entries were
        delivered, a verified event is waiting to be rendered, an event is still
        being verified, or the answer ended during head acquisition before it
        selected an event. A cursor that only advances past rejected events is
        what made an empty window click forever. This rule fires only when the
        work bound lands between events; an answer that ends mid-verification
        keeps its continuation because the in-flight event is undecided and the
        next click finishes that unit.
        """
        return (
            not changes
            and state.scanned_events > start_scanned
            and state.authorized_events == start_authorized
            and state.active is None
        )

    def partial(
        time_bound: bool = False,
    ) -> tuple[list[wire.RecentChange], bool, ChangesState, wire.ChangesScan]:
        if changes:
            # Entries are progress whatever else this answer did.
            return changes, False, state, scan("continuation", False)
        if found_nothing_authorized():
            if observer is not None:
                observer.stop("no_authorized_events")
            return changes, True, state, scan("no_authorized_events", False)
        if time_bound and changes_position(state) == loaded_position:
            # The answer ran out of TIME without moving the position. Every budget
            # in this function is minted fresh per request, so a paused or
            # admission-refused unit can finish next time -- but the time bound is
            # the same next time, and so is the work that just failed to fit inside
            # it. A cursor here carries a position it was never given, which is how
            # an authorized, non-empty library reported "More remain to check" at
            # one whole answer bound per click, forever. A continuation must start
            # somewhere new; when it cannot, this window is all there is.
            if observer is not None:
                observer.stop("window_exhausted")
            return changes, True, state, scan("window_exhausted", False)
        return changes, False, state, scan("continuation", False)

    # Only the first page of a chain probes the population. A continuation
    # either already proved the library non-empty or its probe was cut by the
    # window; re-probing paid the claim read again and, when it kept being cut,
    # produced a no-progress continuation that could not reach content. A
    # continuation lets the bounded scan own the rest: it advances through the
    # ledger or reaches the terminal no_authorized_events rule.
    progressed = (
        state.scanned_events > 0
        or state.authorized_events > 0
        or state.after_time is not None
        or state.accepted_candidate.stage != "candidate"
        or state.accepted_candidate.after_time is not None
    )
    empty = False
    if not progressed and not continuing:
        try:
            # The event ledger is not the library. Read the authorized population
            # first: with nothing in it no ledger event can ever be shown, and
            # enumerating the ledger to reject each one is unbounded work for an
            # answer that must be empty.
            with deadline.work(work_end), transaction.atomic(using=deadline.alias):
                empty = authorized_library_empty(context)
        except ChangesWorkYield:
            # The savepoint has rolled back. The scan below still owns what is left
            # of this request's window and will label its own stop.
            empty = False
    if empty:
        if observer is not None:
            observer.stop("library_empty")
        return [], True, state, scan("authorized_library_empty", False)
    while budget.rows > 8 and len(changes) < limit:
        proposed = state.model_copy(deep=True)
        unit_rows = min(32, budget.rows)
        unit = Budget(rows=unit_rows, text_bytes=budget.text_bytes, candidate_batches=1)
        try:
            # A unit holds the request for at most CATALOG_UNIT_SECONDS. Without a
            # per-unit bound one stuck statement consumed the whole answer window,
            # rolled its savepoint back, and returned an empty page that recorded
            # no progress -- the empty window a reader could only re-request.
            with (
                deadline.work(min(work_end, time.monotonic() + CATALOG_UNIT_SECONDS)),
                transaction.atomic(using=deadline.alias),
            ):
                step = changes_step(context, proposed, unit)
        except ChangesWorkYield:
            if observer is not None:
                observer.interrupted(proposed)
            # The savepoint has rolled back. Discard mutations from this unit,
            # retaining every earlier completed candidate/verification checkpoint.
            if observer is not None and observer.work_stop not in (
                "pre_work_yield",
                "unit_check_yield",
                "sql_yield",
            ):
                observer.stop("unit_check_yield")
            return partial(time_bound=True)
        except BaseException:
            if observer is not None:
                observer.interrupted(proposed)
            raise
        budget.rows -= unit_rows - unit.rows
        budget.text_bytes = unit.text_bytes
        if step.paused or (step.entry is not None and not budget.admit(step.entry)):
            if observer is not None:
                observer.stop("resource_pause" if step.paused else "admission_pause")
            return partial()
        if step.entry is not None:
            changes.append(step.entry)
        if step.complete:
            if observer is not None:
                observer.stop("eof")
            return changes, True, proposed, scan("ledger_exhausted", True)
        if proposed == state:
            # A verifier without sufficient text/row resources must not spin.
            if observer is not None:
                observer.stop("unchanged_unit")
            return partial()
        state = proposed
        if observer is not None:
            observer.checkpoint(state)
    if observer is not None:
        observer.stop("limit" if len(changes) >= limit else "row_budget")
    if len(changes) >= limit:
        return changes, False, state, scan("limit_reached", False)
    return partial()


def recent_changes(
    context: KnowledgeRequestContext,
    *,
    limit: int = 50,
    cursor: str | None = None,
    expected_token: str | None = None,
    identity_format: IdentityFormat | None = None,
) -> wire.RecentChangePage:
    started = time.monotonic()
    with request_trace(bool(cursor), context.request_id) as observer:
        try:
            try:
                with ExitStack() as owned:
                    try:
                        with observer.during("deadline_setup"):
                            deadline = owned.enter_context(
                                changes_deadline(CATALOG_ANSWER_SECONDS)
                            )
                        with observer.during("read"):
                            owned.enter_context(read_leg(context))
                        with observer.during("identity"):
                            owned.enter_context(
                                identity_scope(
                                    context,
                                    identity_format,
                                    selectors=[],
                                    token=cursor or expected_token,
                                )
                            )
                        with observer.during("open_fingerprint"):
                            fp = fingerprint(context)
                            qh = digest(["changes", limit])
                        with observer.during("open_guard"):
                            guard = library_physical_guard(context)
                        with observer.during("restore"):
                            state = (
                                load_state(
                                    context,
                                    cursor,
                                    operation="changes",
                                    query_hash=qh,
                                    current_fingerprint=fp,
                                    state_model=ChangesState,
                                )
                                if cursor
                                else ChangesState(
                                    operation="changes",
                                    query_hash=qh,
                                    grants_hash=digest(sorted(context.access_grants)),
                                    fingerprint=fp,
                                    physical_guard=guard,
                                )
                            )
                            if cursor and expected_token != cursor:
                                raise CatalogChanged(
                                    "Read state does not match continuation"
                                )
                            if (
                                not isinstance(state, ChangesState)
                                or state.physical_guard != guard
                            ):
                                raise CatalogChanged(
                                    "Library changed; refresh the read"
                                )
                            observer.checkpoint(state, initial=True)
                        prepared = time.monotonic() - started
                        observer.prepared(prepared)
                        with observer.during("work"):
                            changes, complete, state, scan = changes_window(
                                context,
                                state,
                                limit,
                                deadline,
                                work_end=deadline.end - prepared - CATALOG_SCAN_SECONDS,
                                continuing=bool(cursor),
                            )
                        with observer.during("close_fingerprint"):
                            if fingerprint(context) != fp:
                                raise CatalogChanged(
                                    "Library changed; refresh the read"
                                )
                        with observer.during("close_guard"):
                            if library_physical_guard(context) != guard:
                                raise CatalogChanged(
                                    "Library changed; refresh the read"
                                )
                        with observer.during("save"):
                            token, receipt = save_state(
                                context, state, count=len(changes)
                            )
                            result = wire.RecentChangePage(
                                entries=changes,
                                pagination=wire.CatalogPagination(
                                    limit=limit,
                                    next_cursor=None if complete else token,
                                    complete=complete,
                                ),
                                read_state=collection_state(
                                    token,
                                    digest(
                                        [
                                            item.model_dump(mode="json")
                                            for item in changes
                                        ]
                                    ),
                                    "changes",
                                    qh,
                                ),
                                receipt=receipt,
                                scan=scan,
                            )
                            observer.response(receipt.request_id)
                    finally:
                        observer.begin("cleanup")
            finally:
                # Includes all owned __exit__ calls, even when one raises.
                observer.end(sys.exc_info()[0] is None)
        except ChangesDeadlineExceeded:
            observer.failure("essential_failure")
            raise
        except CatalogChanged:
            observer.failure("coherence_refusal")
            raise
        except (KnowledgeAuthorizationError, KnowledgeNotFound):
            observer.failure("authorization_refusal")
            raise
        except KnowledgeServiceError:
            observer.failure("invalid_request")
            raise
        except Exception:
            observer.failure("upstream_failure")
            raise
        return result


def history(
    context: KnowledgeRequestContext,
    key: str,
    *,
    claim_revision_id: uuid.UUID | None = None,
    limit: int = 50,
    cursor: str | None = None,
    expected_token: str | None = None,
    identity_format: IdentityFormat | None = None,
) -> wire.HistoryPage:
    with (
        read_leg(context),
        identity_scope(context, identity_format, selectors=[key], token=cursor or expected_token),
    ):
        key = semantic_key(context, key)
        if key.startswith("entity:") and claim_revision_id is None:
            raise KnowledgeServiceError("A selected claim is required")
        accessible_root(context, key, claim_revision_id)
        fp, qh, guard = (
            fingerprint(context),
            digest(["history", key, str(claim_revision_id), limit]),
            library_physical_guard(context),
        )
        state = (
            load_state(
                context,
                cursor,
                operation="history",
                query_hash=qh,
                current_fingerprint=fp,
                state_model=EventState,
            )
            if cursor
            else EventState(
                operation="history",
                query_hash=qh,
                grants_hash=digest(sorted(context.access_grants)),
                fingerprint=fp,
                physical_guard=guard,
            )
        )
        if cursor and expected_token != cursor:
            raise CatalogChanged("Read state does not match continuation")
        if not isinstance(state, EventState) or state.physical_guard != guard:
            raise CatalogChanged("Library changed; refresh the read")
        events, complete = event_window(context, state, limit, key=key, claim_id=claim_revision_id)
        entries = [wire.RevisionSummary.model_validate(item) for item in events]
        if fingerprint(context) != fp or library_physical_guard(context) != guard:
            raise CatalogChanged("Library changed; refresh the read")
        token, _ = save_state(context, state, count=len(entries))
        scope: wire.HistoryScope = (
            "claim_projection"
            if key.startswith("entity:")
            else (
                "article"
                if key.startswith("article:")
                else "whole_native_page" if key.startswith("brain:") else "document"
            )
        )
        if key.startswith(("claim_type:", "object_type:")) or (
            key.startswith("brain:") and complete and state.after_time is None
        ):
            scope = "unavailable"
        return wire.HistoryPage(
            scope=scope,
            entries=entries,
            pagination=wire.CatalogPagination(
                limit=limit, next_cursor=None if complete else token, complete=complete
            ),
            read_state=collection_state(
                token, digest([entry.model_dump(mode="json") for entry in entries]), "history", qh
            ),
        )
