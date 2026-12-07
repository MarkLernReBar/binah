"""Window-bound mentions and verified current-library relationship neighborhoods."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from django.db.models import F, Q
from django.db.models.fields.json import KeyTextTransform, KeyTransform

from pydantic import Field

from . import wiki_catalog_contracts as wire
from ._wiki_catalog_identity_refs import IdentityFormat, identity_scope, public_key, semantic_key
from ._wiki_catalog_documents import root
from ._wiki_catalog_sources import (
    Budget,
    CatalogChanged,
    ClaimProgress,
    DeliveryProgress,
    PhysicalReadGuard,
    Scalar,
    PrivateState,
    Progress,
    Selector,
)
from ._wiki_catalog_sources import SourceSlice as TextSlice
from ._wiki_catalog_sources import (
    VerificationProgress,
    VerifiedPage,
    claim_metadata,
    digest,
    earlier,
    fingerprint,
    identity_rows,
    load_state,
    memoized_queryset,
    read_leg,
    request_memo,
    save_state,
    scalar,
    scoped,
    verify_claim,
)
from ._wiki_catalog_windows import (
    WindowMaterial,
    content_window_affordable,
    observed_native_body,
    read_content_window,
    verify_page,
)
from .models import (
    AcceptedKnowledgeRelationship,
    BrainClaim,
    BrainPage,
    BrainPageRevision,
    KnowledgeRevision,
)
from .services import KnowledgeNotFound, KnowledgeRequestContext, KnowledgeServiceError
from .wiki_articles import canonical_slug
from .wiki_catalog import (
    DEFAULT_POPULATION_ORDER,
    begin_population,
    library_physical_guard,
    next_identity,
)

if TYPE_CHECKING:
    from .wiki_catalog_graph import Basis, LibraryCollector


class MentionProgress(wire.Closed):
    field: int = 0
    offset: int = 0
    opening: int | None = None
    pipe: int | None = None
    closing: int | None = None
    prefix_offset: int = 0
    prefix_open: int | None = None
    prefix_close: int | None = None
    duplicate: bool = False
    target: VerificationProgress | None = None


class LinkState(PrivateState):
    fields: list[TextSlice] = Field(default_factory=list, max_length=100)
    mention: MentionProgress = Field(default_factory=MentionProgress)
    page: VerifiedPage | None = None
    bindings: list[wire.PageReadBinding] = Field(default_factory=list, max_length=50)
    source_tokens: list[wire.Token] = Field(default_factory=list, max_length=50)
    source_index: int = 0
    origin: Progress = Field(default_factory=lambda: begin_population(wire.CatalogQuery()))
    origin_reader: DeliveryProgress | None = None
    origin_binding: wire.PageReadBinding | None = None
    edge_after: uuid.UUID | None = None
    edge_claim: ClaimProgress | None = None
    edge_phase: int = 0
    # "library" is the private catalog-graph walk; it is never a public LinkDirection.
    direction: Literal["outgoing", "incoming", "graph", "library"] = "outgoing"
    depth: Literal[1, 2] = 1
    graph_pass: int = 1
    nodes: list[tuple[wire.SemanticIdentity, int]] = Field(default_factory=list, max_length=50)
    node_limit_reached: bool = False
    node_pending: bool = False
    nodes_loaded: int = 0
    edges_loaded: int = 0
    visible_hash: str = ""


@dataclass(frozen=True)
class BoundWindow:
    page: VerifiedPage
    material: WindowMaterial
    start: DeliveryProgress
    binding: wire.PageReadBinding


def binding_for(
    window: WindowMaterial, page: VerifiedPage, *, index: int, fingerprint_value: str
) -> wire.PageReadBinding:
    body_hash = digest(
        {
            "content_window_index": index,
            "content": window.content.model_dump(mode="json"),
            "properties": [item.model_dump(mode="json") for item in window.properties],
        }
    )
    current = (
        window.displayed_revision
        if page.displayed_revision == page.current_revision
        else page.current_revision
    )
    return wire.PageReadBinding(
        page_key=public_key(page.page_key, page.root_id),
        displayed_revision=window.displayed_revision,
        current_revision=current,
        content_window_index=index,
        body_hash=body_hash,
        link_basis_hash=digest([page.composition_hash, index, body_hash, fingerprint_value]),
        temporal_basis=(
            "current_library"
            if page.displayed_revision == page.current_revision
            else "historical_body_current_visibility"
        ),
    )


def fields_for(source: BoundWindow) -> list[TextSlice]:
    content, page = source.material.content, source.page
    fields = []
    if isinstance(content, (wire.ArticleContent, wire.NativeContent)):
        span = content.markdown_span
        if span.end > span.start:
            fields.append(
                TextSlice(
                    kind=("article" if isinstance(content, wire.ArticleContent) else "native"),
                    identity=page.selected_id,
                    start=span.start,
                    end=span.end,
                )
            )
    if isinstance(content, wire.NativeContent):
        for index, claim in enumerate(content.claims):
            fields.append(
                TextSlice(
                    kind="claim" if page.selected_id == page.root_id else "frozen",
                    identity=claim.id if page.selected_id == page.root_id else page.selected_id,
                    ordinal=source.start.ordinal + index,
                    start=claim.text_span.start,
                    end=claim.text_span.end,
                )
            )
    return fields


def field_rows(context: KnowledgeRequestContext, field: TextSlice):
    if field.kind == "article":
        return scoped(KnowledgeRevision, context).filter(id=field.identity), KeyTextTransform(
            "body", "payload"
        )
    if field.kind == "claim":
        return scoped(BrainClaim, context).filter(
            id=field.identity, page__organization_id=context.organization_id
        ), F("text")
    if field.kind == "frozen":
        return scoped(BrainPageRevision, context).filter(
            id=field.identity, page__organization_id=context.organization_id
        ), KeyTextTransform("text", KeyTransform(str(field.ordinal), F("claims")))
    model = (
        BrainPage
        if scoped(BrainPage, context).filter(id=field.identity).exists()
        else BrainPageRevision
    )
    return scoped(model, context).filter(id=field.identity), F("body")


def field_scalar(
    context: KnowledgeRequestContext, field: TextSlice, offset: int, budget: Budget
) -> Scalar | None:
    if offset < 0:
        raise ValueError("Negative scalar offset")
    if budget.rows < 1 or budget.text_bytes < 6:
        return None
    if field.kind == "native":
        found, value = observed_native_body(context, field.identity, offset, budget)
        if found:
            return value
    rows, expression = field_rows(context, field)
    # Preserve BrainPage-first UUID collision behavior before frozen reuse.
    if field.kind == "native" and rows.model is BrainPageRevision:
        found, value = observed_native_body(
            context, field.identity, offset, budget, frozen_model=True
        )
        if found:
            return value
    return scalar(rows, expression, offset, budget)


def address_at(
    context: KnowledgeRequestContext, field: TextSlice, opening: int, closing: int, budget: Budget
) -> tuple[str, str] | None:
    value = field_scalar(context, field, opening + 2, budget)
    if value is None:
        return None
    inner = value.fragment[: closing - opening - 2]
    target, separator, alias = inner.partition("|")
    if len(target) > 700 or (len(inner) < closing - opening - 2 and not separator):
        return "", " ".join(inner.split())[:240]
    return " ".join(target.split()), " ".join((alias if separator else target).split())[:240]


def prior_mention(
    context: KnowledgeRequestContext,
    field: TextSlice,
    progress: MentionProgress,
    target: str,
    budget: Budget,
) -> bool | None:
    """Bounded prefix scan: no prior target text or unbounded seen-set is stored."""
    end = progress.opening or 0
    while progress.prefix_offset < end or progress.prefix_close is not None:
        if progress.prefix_close is not None and progress.prefix_open is not None:
            address = address_at(
                context, field, progress.prefix_open, progress.prefix_close, budget
            )
            if address is None:
                return None
            progress.prefix_close = progress.prefix_open = None
            if address[0] and canonical_slug(address[0]) == canonical_slug(target):
                return True
        if progress.prefix_offset >= end:
            break
        value = field_scalar(context, field, progress.prefix_offset, budget)
        if value is None:
            return None
        text = value.fragment[: end - progress.prefix_offset]
        if not text:
            raise CatalogChanged("Source text changed")
        consumed = len(text) if progress.prefix_offset + len(text) == end else max(1, len(text) - 1)
        index = 0
        while index < consumed:
            pair = text[index : index + 2]
            if pair == "[[":
                progress.prefix_open = progress.prefix_offset + index
                index += 2
                continue
            if pair == "]]" and progress.prefix_open is not None:
                progress.prefix_close = progress.prefix_offset + index
                progress.prefix_offset += index + 2
                break
            index += 1
        else:
            progress.prefix_offset += consumed
    return False


def next_mention(
    context: KnowledgeRequestContext, state: LinkState, budget: Budget
) -> tuple[str, str] | None:
    progress = state.mention
    while progress.field < len(state.fields) and budget.rows and budget.text_bytes >= 4:
        field = state.fields[progress.field]
        if progress.closing is not None and progress.opening is not None:
            address = address_at(context, field, progress.opening, progress.closing, budget)
            if address is None:
                return None
            duplicate = prior_mention(context, field, progress, address[0], budget)
            if duplicate is None:
                return None
            if duplicate:
                progress.opening = progress.closing = progress.pipe = None
                progress.prefix_offset = 0
                progress.prefix_open = progress.prefix_close = None
                continue
            return address
        if progress.offset >= field.end:
            progress.field += 1
            progress.offset, progress.opening, progress.pipe = 0, None, None
            continue
        value = field_scalar(context, field, progress.offset, budget)
        if value is None:
            return None
        text = value.fragment[: field.end - progress.offset]
        if not text:
            raise CatalogChanged("Source text changed")
        # One-character overlap keeps delimiters intact without saving source text.
        consumed = len(text) if progress.offset + len(text) == field.end else max(1, len(text) - 1)
        index = 0
        while index < consumed:
            absolute = progress.offset + index
            pair = text[index : index + 2]
            if pair == "[[":
                progress.opening, progress.pipe = absolute, None
                index += 2
                continue
            if progress.opening is not None and text[index] == "|" and progress.pipe is None:
                progress.pipe = absolute
            if pair == "]]" and progress.opening is not None:
                if absolute + 2 > field.start:
                    progress.closing = absolute
                    progress.offset = absolute + 2
                    return next_mention(context, state, budget)
                progress.opening = None
            index += 1
        progress.offset += consumed
    return None


def target_key(context: KnowledgeRequestContext, address: str, native: bool) -> str | None:
    if address.lower().startswith(("entity-ref:", "entity-anchor:")):
        return semantic_key(context, address)
    if address.startswith(("entity:", "article:", "brain:", "playbook:", "motion_brief:")):
        return address
    if not address:
        return None
    if not native:
        return "article:" + canonical_slug(address)
    matches = list(
        scoped(BrainPage, context)
        .filter(status="accepted", source_projection_id__isnull=True)
        .filter(Q(slug=canonical_slug(address)) | Q(title__iexact=" ".join(address.split())))
        .order_by("id")
        .values_list("id", flat=True)[:2]
    )
    if not matches:
        matches = list(
            scoped(BrainPage, context)
            .filter(status="accepted")
            .filter(Q(slug=canonical_slug(address)) | Q(title__iexact=" ".join(address.split())))
            .order_by("id")
            .values_list("id", flat=True)[:2]
        )
    return f"brain:{matches[0]}" if len(matches) == 1 else None


def append_link(links: list[wire.Link], candidate: wire.Link, budget: Budget) -> bool:
    if not budget.admit(candidate):
        return False
    links.append(candidate)
    return True


def outgoing(
    context: KnowledgeRequestContext,
    state: LinkState,
    binding: wire.PageReadBinding | None,
    budget: Budget,
    limit: int,
    *,
    whole: bool = False,
    emit: Callable[[wire.Link, Basis], bool] | None = None,
) -> tuple[list[wire.Link], bool]:
    page = state.page
    if page is None:
        raise ValueError("Verified link source required")
    links: list[wire.Link] = []
    keep = emit or (lambda link, _: append_link(links, link, budget))
    sent = 0
    state.recheck_after = earlier(state.recheck_after, page.recheck_after)
    if page.authority == "accepted_claims":
        members = identity_rows(context).filter(_key=page.page_key)
        if binding is None and not whole:
            raise ValueError("Window binding required")
        displayed = binding.displayed_revision if binding else None
        if not whole and isinstance(displayed, wire.AcceptedSet):
            members = members.filter(id__in=displayed.current_revision_ids)
        elif isinstance(displayed, wire.AcceptedClaim):
            members = members.filter(id=displayed.revision_id)
        edges = scoped(AcceptedKnowledgeRelationship, context).filter(
            source_projection_id__in=members.values("projection_id"),
            source_projection__organization_id=context.organization_id,
            target_projection__organization_id=context.organization_id,
            evidence_revision__organization_id=context.organization_id,
        )
        if state.edge_after:
            edges = edges.filter(id__gt=state.edge_after)
        effective = min(limit, budget.rows // 3)
        # Whole-library and incoming traversal may let an actually fetched empty
        # batch prove EOF: it evaluated the same predicate the terminal exists()
        # probe would repeat. A zero-sized slice is not EOF, and the embedded
        # window path and the bounded direction="graph" mode keep their probe.
        empty_batch_eof = whole and state.direction in ("library", "incoming") and effective > 0
        batch_had_rows = False
        for edge in edges.order_by("id").values(
            "id",
            "source_projection__current_revision_id",
            "target_projection_id",
            "evidence_revision_id",
            "relationship_type",
        )[:effective]:
            batch_had_rows = True
            budget.take(3)
            target_memo = request_memo(context, "edge_target_key")
            target_projection = edge["target_projection_id"]
            if target_memo is not None and target_projection in target_memo:
                target = target_memo[target_projection]
            else:
                target = (
                    memoized_queryset(
                        context,
                        ("identity_rows_indexed",),
                        lambda: identity_rows(context, indexed=True),
                    )
                    .filter(projection_id=target_projection)
                    .order_by()
                    .values_list("_key", flat=True)
                    .first()
                )
                if target_memo is not None:
                    target_memo[target_projection] = target
            references = [
                edge["source_projection__current_revision_id"],
                edge["evidence_revision_id"],
            ]
            allowed = bool(target)
            while allowed and state.edge_phase < len(references):
                state.edge_claim = state.edge_claim or ClaimProgress(
                    revision_id=references[state.edge_phase], historical=state.edge_phase == 1
                )
                visible, expiry = verify_claim(context, state.edge_claim, budget)
                state.recheck_after = earlier(state.recheck_after, expiry)
                if visible is None:
                    return links, False
                allowed = visible
                state.edge_phase, state.edge_claim = state.edge_phase + 1, None
            if allowed:
                state.mention.target = state.mention.target or VerificationProgress(
                    selector=Selector(page_key=target)
                )
                edge_target = verify_page(context, state.mention.target, budget)
                state.recheck_after = earlier(
                    state.recheck_after,
                    (
                        edge_target.recheck_after
                        if edge_target
                        else state.mention.target.recheck_after
                    ),
                )
                if edge_target is None:
                    return links, False
                # Whole scope binds the exact claim: its claim-focused window 0 emits this link.
                claim = wire.AcceptedClaim(revision_id=references[0])
                source: tuple[wire.RevisionRef, int] = (claim, 0)
                if not whole and binding is not None:
                    source = (binding.displayed_revision, binding.content_window_index)
                candidate = wire.Link(
                    origin="accepted_relationship",
                    source_page_key=public_key(page.page_key, page.root_id),
                    source_revision=source[0],
                    source_content_window_index=source[1],
                    target_page_key=public_key(edge_target.page_key, edge_target.root_id),
                    target_revision=edge_target.current_revision,
                    relationship_type=edge["relationship_type"],
                    resolution="resolved",
                    anchor_text=edge["relationship_type"],
                    context_excerpt=None,
                    evidence_revision_id=edge["evidence_revision_id"],
                )
                if not keep(candidate, claim):
                    return links, False
                state.mention.target = None
            state.edge_after = edge["id"]
            state.edge_phase, state.edge_claim = 0, None
        if empty_batch_eof and not batch_had_rows:
            return links, True
        return links, (
            not edges.filter(id__gt=state.edge_after).exists()
            if state.edge_after
            else not edges.exists()
        )
    if page.authority not in ("authored_article", "native_brain"):
        return [], True
    if binding is None:
        raise ValueError("Window binding required")
    while sent < limit and budget.rows and budget.text_bytes >= 4:
        address = next_mention(context, state, budget)
        if address is None:
            break
        target, anchor = address
        try:
            key = target_key(context, target, page.authority == "native_brain")
        except (KnowledgeNotFound, KnowledgeServiceError):
            key = None
        verified: VerifiedPage | Literal[False] | None = None
        if key:
            state.mention.target = state.mention.target or VerificationProgress(
                selector=Selector(page_key=key)
            )
            try:
                verified = verify_page(context, state.mention.target, budget)
            except KnowledgeNotFound:
                verified = False
            state.recheck_after = earlier(
                state.recheck_after,
                verified.recheck_after if verified else state.mention.target.recheck_after,
            )
            if verified is None:
                return links, False
        candidate = wire.Link(
            origin="native_mention" if page.authority == "native_brain" else "article_mention",
            source_page_key=public_key(page.page_key, page.root_id),
            source_revision=binding.displayed_revision,
            source_content_window_index=binding.content_window_index,
            target_page_key=public_key(verified.page_key, verified.root_id) if verified else None,
            target_revision=verified.current_revision if verified else None,
            relationship_type=None,
            resolution="resolved" if verified else "unresolved_or_unavailable",
            anchor_text=anchor,
            context_excerpt=None,
            evidence_revision_id=None,
        )
        field, opening = state.fields[state.mention.field], state.mention.opening or 0
        span = field.model_copy(update={"start": opening, "end": (state.mention.closing or 0) + 2})
        if not keep(candidate, span):
            return links, False
        sent += 1
        state.mention.opening = state.mention.closing = state.mention.pipe = None
        state.mention.target = None
        state.mention.prefix_offset = 0
        state.mention.prefix_open = state.mention.prefix_close = None
    return links, state.mention.field == len(state.fields)


def compose_links(
    context: KnowledgeRequestContext,
    source: BoundWindow,
    state: wire.PageReadState,
    budget: Budget,
    *,
    private_fingerprint: str,
    limit: int = 100,
) -> tuple[wire.LinkPage, datetime | None]:
    progress = LinkState(
        operation="links",
        query_hash=link_query([state], "outgoing", 1, limit, False),
        source_tokens=[state.scope_token],
        grants_hash=digest(sorted(context.access_grants)),
        fingerprint=private_fingerprint,
        physical_guard=library_physical_guard(context),
        page=source.page,
        fields=fields_for(source),
        bindings=[source.binding],
        binding=source.binding,
        recheck_after=source.page.recheck_after,
    )
    links, complete = outgoing(context, progress, source.binding, budget, limit)
    token, _ = save_state(context, progress, count=len(links))
    result = wire.LinkPage(
        links=links,
        read_state=state,
        pagination=wire.CatalogPagination(
            limit=limit, next_cursor=None if complete else token, complete=complete
        ),
        truncated=not complete,
        visible_count=len(links),
        direction="outgoing",
        history_availability="available",
    )
    return result, progress.recheck_after


def source_state(
    context: KnowledgeRequestContext,
    token: str,
    fp: str,
    guard: PhysicalReadGuard | None,
    budget: Budget,
) -> tuple[DeliveryProgress, list[TextSlice], wire.PageReadState]:
    if not budget.take(4):
        raise ValueError("Source admission exceeded the fixed selection bound")
    # No library-wide existence probe here. The page read's private state is
    # loaded immediately below (it validates the token, this caller's grants,
    # the library fingerprint and the physical guard) and the verified root is
    # then re-read through ``claim_metadata`` or ``root``, which raise
    # ``KnowledgeNotFound`` for a page that is gone or no longer visible.
    # ``accessible_root`` would instead evaluate the derived-key annotation
    # over every accepted revision -- the whole library, once per source -- to
    # answer what those two point reads already answer.
    private = load_state(context, token, operation="page", current_fingerprint=fp)
    if private.binding is None or not isinstance(private.reader, DeliveryProgress):
        raise KnowledgeNotFound("Page unavailable")
    if private.physical_guard != guard:
        raise CatalogChanged("Page changed; refresh the read")
    page = private.reader.verified
    if page.authority in ("accepted_claims", "derived_view"):
        if claim_metadata(context, page.root_id) is None:
            raise KnowledgeNotFound("Page unavailable")
    else:
        root(context, page.selector)
    state = wire.PageReadState(
        **private.binding.model_dump(),
        scope_token=token,
        library_fingerprint=page.composition_hash,
        observed_at=private.observed_at,
    )
    return private.reader, private.link_fields, state


def link_query(
    states: list[wire.PageReadState], direction: str, depth: int, limit: int, batch: bool
) -> str:
    return digest(
        [
            "POST" if batch else "GET",
            [state.model_dump(mode="json") for state in states],
            direction,
            depth,
            limit,
        ]
    )


def read_links(
    context: KnowledgeRequestContext,
    page_keys: list[str],
    *,
    expected_token: str | None = None,
    cursor: str | None = None,
    limit: int = 100,
    direction: wire.LinkDirection = "outgoing",
    depth: Literal[1, 2] = 1,
    source_states: list[wire.PageReadState] | None = None,
    identity_format: IdentityFormat | None = None,
) -> wire.LinkPage:
    batch = source_states is not None
    if source_states is not None:
        request = wire.BatchLinkRequest(
            sources=source_states, direction=direction, depth=depth, limit=limit, cursor=cursor
        )
        if page_keys != [item.page_key for item in request.sources] or (
            not cursor and expected_token
        ):
            raise KnowledgeServiceError("Invalid link selection")
        tokens = [item.scope_token for item in request.sources]
    else:
        if not expected_token or len(page_keys) != 1:
            raise KnowledgeServiceError("A page read state is required")
        tokens = [expected_token]
    with (
        read_leg(context),
        identity_scope(context, identity_format, selectors=page_keys, token=cursor or tokens[0]),
    ):
        fp, guard, budget = fingerprint(context), library_physical_guard(context), Budget()
        admitted = [source_state(context, token, fp, guard, budget) for token in tokens]
        states = [state for _, _, state in admitted]
        if [state.page_key for state in states] != page_keys or (batch and states != source_states):
            raise KnowledgeNotFound("Page unavailable")
        bindings = [
            wire.PageReadBinding.model_validate(
                state.model_dump(include=set(wire.PageReadBinding.model_fields))
            )
            for state in states
        ]
        qh = link_query(states, direction, depth, limit, batch)
        if cursor:
            if batch and expected_token != cursor:
                raise KnowledgeNotFound("Page unavailable")
            progress = load_state(
                context,
                cursor,
                operation="links",
                query_hash=qh,
                current_fingerprint=fp,
                state_model=LinkState,
            )
            if (
                not isinstance(progress, LinkState)
                or progress.source_tokens != tokens
                or progress.bindings != bindings
            ):
                raise KnowledgeNotFound("Page unavailable")
            if progress.physical_guard != guard:
                raise CatalogChanged("Library changed; refresh the read")
        else:
            progress = LinkState(
                operation="links",
                query_hash=qh,
                grants_hash=digest(sorted(context.access_grants)),
                fingerprint=fp,
                physical_guard=guard,
                binding=bindings[0] if not batch else None,
                bindings=bindings,
                source_tokens=tokens,
                direction=direction,
                depth=depth,
                nodes=[(semantic_key(context, key), 0) for key in dict.fromkeys(page_keys)],
            )
        for reader, _, _ in admitted:
            progress.recheck_after = earlier(progress.recheck_after, reader.verified.recheck_after)
        historical = direction != "outgoing" and any(
            binding.temporal_basis != "current_library" for binding in bindings
        )
        links: list[wire.Link] = []
        complete = historical
        if not historical and direction == "outgoing":
            while progress.source_index < len(admitted) and len(links) < limit:
                reader, fields, _ = admitted[progress.source_index]
                if progress.page is None:
                    progress.page, progress.fields = reader.verified, fields
                found, done = outgoing(
                    context, progress, bindings[progress.source_index], budget, limit - len(links)
                )
                links.extend(found)
                if not done:
                    break
                progress.source_index += 1
                progress.page, progress.fields = None, []
                progress.mention, progress.edge_after = MentionProgress(), None
            complete = progress.source_index == len(admitted)
        elif not historical:
            links, complete = reverse_links(context, progress, budget, limit)
        if fingerprint(context) != fp or library_physical_guard(context) != guard:
            raise CatalogChanged("Library changed; refresh body and links")
        token, _ = save_state(context, progress, count=len(links))
        state: wire.PageReadState | wire.BatchLinkReadState = (
            wire.BatchLinkReadState(
                scope_token=token,
                library_fingerprint=digest(
                    [
                        [item.library_fingerprint, binding.model_dump(mode="json")]
                        for item, binding in zip(states, bindings, strict=True)
                    ]
                ),
                observed_at=progress.observed_at,
                query_hash=qh,
                sources=bindings,
            )
            if batch
            else states[0]
        )
        return wire.LinkPage(
            links=links,
            read_state=state,
            pagination=wire.CatalogPagination(
                limit=limit, next_cursor=None if complete else token, complete=complete
            ),
            truncated=not complete or progress.node_limit_reached,
            visible_count=len(links),
            direction=direction,
            history_availability="historical_graph_not_recorded" if historical else "available",
        )


def reverse_links(
    context: KnowledgeRequestContext,
    state: LinkState,
    budget: Budget,
    limit: int,
    sink: LibraryCollector | None = None,
) -> tuple[list[wire.Link], bool]:
    """One resumable identity walk. A sink admits every page as a node and follows no edge."""
    links: list[wire.Link] = []
    # The walk's order is part of its position. A token written under another order --
    # including one from before the order existed -- would end its walk early and report
    # the link page complete, so it is refused the way any other moved library is.
    if state.origin.order != DEFAULT_POPULATION_ORDER:
        raise CatalogChanged("Library changed; refresh body and links")
    roots = {semantic_key(context, binding.page_key) for binding in state.bindings}
    charged = None
    while budget.rows > 8 and budget.text_bytes >= 4 and len(links) < limit:
        if sink is not None and not sink.room():
            return links, False
        candidate = next_identity(context, state.origin)
        if candidate is None:
            if state.direction == "graph" and state.graph_pass < state.depth:
                state.graph_pass += 1
                state.origin = begin_population(wire.CatalogQuery())
                continue
            return links, True
        key, after = candidate
        if sink is not None and key != charged:
            charged = key
            budget.take()
            budget.take_page()
        if state.origin.reader is None:
            state.origin.reader = VerificationProgress(selector=Selector(page_key=key))
        if isinstance(state.origin.reader, VerificationProgress):
            try:
                page = verify_page(context, state.origin.reader, budget)
            except KnowledgeNotFound:
                state.origin.after, state.origin.reader = after, None
                continue
            state.recheck_after = earlier(
                state.recheck_after,
                page.recheck_after if page else state.origin.reader.recheck_after,
            )
            if page is None:
                return links, False
            if page.alias_from or (page.authority == "governed_document" and sink is None):
                state.origin.after, state.origin.reader = after, None
                continue
            state.origin.reader = DeliveryProgress(verified=page)
            state.node_pending = sink is not None
        reader = state.origin.reader
        if sink is not None and state.node_pending:
            if not sink.node(reader.verified):
                return links, False
            state.node_pending = False
        if reader.verified.authority == "governed_document":  # metadata-only node
            state.origin.after, state.origin.reader = after, None
            continue
        windowless = sink is not None and reader.verified.authority == "accepted_claims"
        if state.origin_reader is None:
            state.page, state.mention, state.edge_after = reader.verified, MentionProgress(), None
            state.fields, state.origin_binding = [], None
            if not windowless:
                if not content_window_affordable(reader, budget):
                    # Verification spent the rows this window needs; resume
                    # from the verified reader on the next request.
                    return links, False
                start = reader.model_copy(deep=True)
                material = read_content_window(context, reader, budget)
                binding = binding_for(
                    material,
                    reader.verified,
                    index=start.window_index,
                    fingerprint_value=reader.verified.composition_hash,
                )
                state.fields = fields_for(BoundWindow(reader.verified, material, start, binding))
                state.origin_binding = binding
                state.origin.matched = material.complete
            state.origin_reader = reader.model_copy(deep=True)
        if state.origin_binding is None and not windowless:
            raise KnowledgeNotFound("Page unavailable")
        room, emit = (limit - len(links), None) if sink is None else (sink.edge_room(), sink.edge)
        candidates, done = outgoing(
            context, state, state.origin_binding, budget, room, whole=True, emit=emit
        )
        nodes = {node for node, depth in state.nodes if depth < state.graph_pass}
        for link in candidates:
            source_key = semantic_key(context, link.source_page_key)
            target_key_value = (
                semantic_key(context, link.target_page_key) if link.target_page_key else None
            )
            included = (
                target_key_value in roots
                if state.direction == "incoming"
                else (source_key in nodes or target_key_value in nodes)
            )
            if state.graph_pass > 1 and (
                source_key in roots or target_key_value in roots
            ):
                included = False
            if included:
                endpoint = (
                    source_key if source_key not in nodes else target_key_value
                )
                if endpoint and endpoint not in {node for node, _ in state.nodes}:
                    if len(state.nodes) == 50:
                        state.node_limit_reached = True
                        continue
                    state.nodes.append((endpoint, state.graph_pass))
                links.append(link)
        if not done:
            return links, False
        state.origin_reader = None
        if state.origin.matched or reader.verified.authority == "accepted_claims":
            state.origin.after, state.origin.reader = after, None
        else:
            reader.window_index += 1
    return links, False
