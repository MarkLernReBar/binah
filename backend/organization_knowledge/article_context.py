"""Slice 1B: accepted wiki articles in gateway context (PRD decision D3).

Articles are a second content kind. They are authored text whose acceptance
is wiki-local and atomic at save, so they can never ride the ``claims`` list:
projecting an article as a claim would invent claim provenance and let
authored text pass as evidence-backed. This module recalls them through the
living-wiki substrate helpers, ranks them with the Slice 1 recall approach,
exposes the bounded ``articles`` section for the two gateway read paths, and
enforces the guardrails that keep authored text labelled and bounded.

Rules implemented here (PRD Slice 1B):

* **Recall** considers only the current revision of each active,
  non-tombstoned article (``wiki_articles._active_article_objects`` and
  ``wiki_articles._hidden_slugs``), reuses the Slice 1 tokenizer and ranking
  approach (whole-phrase hit first, then distinct matched terms, then the
  deterministic key; a title hit ranks above a body-only hit), and caps at
  ``ARTICLE_MAX_CANDIDATES``. The text lives in
  ``KnowledgeRevision.payload`` (``title``, ``body``), served by the
  expression trigram GIN index ``ok_revision_article_text_gin``.
* **A revision saved by an agent is excluded.** The save receipt records
  ``saved_by_kind`` (``member`` or ``agent``) at insert; a revision whose
  receipt says ``agent`` never reaches gateway context until a member
  approves it (Slice 8a). The marker defaults to ``member`` for receipts
  written before this slice, which is correct: no agent save path existed.
* **Untrusted text is labelled and bounded.** Every returned item carries
  ``epistemic_class: "authored"`` and ``trust: "authored_unreviewed"``.
  Excerpts are capped at ``ARTICLE_EXCERPT_CHARS``, cut at a paragraph or
  sentence boundary, and at most ``ARTICLE_MAX_RETURNED`` items return
  under at most ``ARTICLE_TOKEN_SHARE`` of ``max_context_tokens``. Claims
  are budgeted first, so a long article cannot displace a claim. Articles
  left out are counted in ``articles_omitted``, never dropped silently.
* **No intake identity.** Items carry the canonical subject key, slug, title,
  excerpt, class, trust, revision number, save time, deep link and
  selection weight — no ``KnowledgeObject``/``KnowledgeRevision`` id, no
  ``current_revision_id``, no foreign-key value (the #1932 output rule).
* **The judge may reorder articles, nothing else.** The article rerank is
  one extra request of at most 16 questions through the Slice 1 job
  (``judgment_rerank.rerank_candidates``), inside the SAME monotonic
  2.0 s deadline as the claim rerank — one deadline for the whole read.
  Any failure falls back to recall order. Selection weights come from
  recall, not from the judge: a judge result is evidence about order and
  never manufactures a weight.

The per-org kill switch ``knowledge_articles_in_context_enabled``
(``Organization.settings``, default ON per D3/D8) is checked by the callers
before anything here runs: a flag-off organization makes ZERO article
queries.
"""

from __future__ import annotations

import math
import hashlib
import json
import re
from contextlib import contextmanager
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Mapping, Sequence, Literal, Iterator

from django.db import connections, transaction
from pydantic import BaseModel, ConfigDict, Field
from users.command_center_service import LinkedMembershipAuthority
from urllib.parse import quote

from django.db.models import Case, Exists, IntegerField, OuterRef, Q, Value, When
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Lower

from tenancy.connection_manager import current_tenant_db_alias

from .judgment_rerank import RerankCandidate
from .models import KnowledgeAccessReceipt, KnowledgeRevision
from .services import (
    KnowledgeRequestContext,
    _bind_database_scope,
    _validate_context,
    _canonical_json,
)
from .wiki_articles import (
    ARTICLE_OBJECT_TYPE,
    SAVED_BY_AGENT,
    _active_article_objects,
    _hidden_slugs,
    article_subject_key,
)

#: Per-org kill switch. Default ON (D3, D8): only an explicit ``false``
#: removes the ``articles`` section, without a deploy.
ARTICLES_FLAG = "knowledge_articles_in_context_enabled"

#: Article recall window: one rerank request of at most 16 questions.
ARTICLE_MAX_CANDIDATES = 16

#: At most this many articles are returned from one read.
ARTICLE_MAX_RETURNED = 5

#: Excerpt cap; the cut lands on a paragraph or sentence boundary.
ARTICLE_EXCERPT_CHARS = 1_500

#: Share of ``max_context_tokens`` articles may consume. Claims are
#: budgeted first, so this is a ceiling on the article section, not a
#: reservation taken away from claims.
ARTICLE_TOKEN_SHARE = 0.25

#: The epistemic class of authored wiki text. Never ``observed``,
#: ``asserted`` or ``derived``, and never a claim class.
ARTICLE_EPISTEMIC_CLASS = "authored"

#: The trust label every article item carries: authored, and not reviewed
#: as evidence before it reaches a consumer prompt.
ARTICLE_TRUST = "authored_unreviewed"


def articles_in_context_enabled(context: Any) -> bool:
    """Read the per-org article kill switch from ``Organization.settings``.

    Default ON (D3, D8): a missing flag, ``None`` or any non-``false`` value
    keeps articles in context; only an explicit ``false`` removes the
    ``articles`` section without a deploy. Mirrors
    ``judgment_rerank.rerank_enabled`` except for the default.
    """
    from users.models import Organization

    row = Organization.objects.filter(id=context.organization_id).first()
    if row is None:
        return False
    return (row.settings or {}).get(ARTICLES_FLAG) is not False


@dataclass(frozen=True)
class ArticleCandidate:
    """One recalled article, after authorization and agent exclusion."""

    ref: str
    subject_slug: str
    title: str
    body: str
    revision_number: int
    saved_at: datetime
    selection_weight: float

    def as_rerank_candidate(self) -> RerankCandidate:
        """The Slice 1 judge candidate for this article.

        ``ref`` is the canonical subject key (no intake identity) and the
        text is the title plus the body; the job's ``as_state`` truncates
        it to ``RERANK_CANDIDATE_TEXT_CHARS`` itself.
        """
        return RerankCandidate(
            ref=self.ref,
            object_type=ARTICLE_OBJECT_TYPE,
            subject_ref=self.subject_slug,
            text=f"{self.title}\n{self.body}",
        )


def _excerpt(body: str) -> str:
    """The first ``ARTICLE_EXCERPT_CHARS`` characters, cut at a boundary.

    The cut lands on the latest paragraph break inside the window, else the
    latest sentence end, else the hard cap. A body within the cap is
    returned whole.
    """
    text = str(body or "")
    if len(text) <= ARTICLE_EXCERPT_CHARS:
        return text
    window = text[:ARTICLE_EXCERPT_CHARS]
    if window.endswith("."):
        return window
    paragraph = window.rfind("\n\n")
    if paragraph > 0:
        return window[:paragraph]
    sentence = max(window.rfind(". "), window.rfind(".\n"))
    if sentence > 0:
        # Keep the sentence-ending punctuation, and the space or newline that
        # follows it when one does, so the cut never drops a bare period.
        end = sentence + 2 if window[sentence + 1 : sentence + 2].isspace() else sentence + 1
        return window[:end]
    return window


def article_href(subject_slug: str) -> str:
    """The wiki deep link by slug (the page route the wiki UI reads)."""
    quoted = quote(article_subject_key(subject_slug), safe="")
    return f"/organization-knowledge/wiki/pages/{quoted}/"


def _agent_saved_receipts(organization_id: uuid.UUID):
    """Publish receipts whose save was made by an agent, for this org.

    Correlated against the recalled revision's ``id`` through ``OuterRef``;
    see :func:`recall_article_candidates`. A receipt written before this
    slice carries no ``saved_by_kind`` and therefore never matches, which
    is the correct default: no agent save path existed.
    """
    return KnowledgeAccessReceipt.objects.using(current_tenant_db_alias()).filter(
        organization_id=organization_id,
        operation="publish",
        metadata__saved_by_kind=SAVED_BY_AGENT,
        target_revision_id=OuterRef("id"),
    )


def annotate_article_text(queryset):
    """Annotate the lowered title/body match columns the article index serves.

    ``Lower(payload ->> 'title'/'body')`` with a lowercase ``LIKE`` is exactly
    the shape ``ok_revision_article_text_gin`` indexes -- ``icontains``
    compiles to ``UPPER(col) LIKE UPPER(pattern)``, which the index cannot
    serve. Shared by the ranked recall and the query-plan probe.
    """
    return queryset.annotate(
        _title_text=Lower(KeyTextTransform("title", "payload")),
        _body_text=Lower(KeyTextTransform("body", "payload")),
    )


def _article_text_match(phrase: str, terms: Sequence[str]):
    """The whole-phrase-or-any-term LIKE match over the lowered annotations."""
    match = Q(_title_text__contains=phrase) | Q(_body_text__contains=phrase)
    for term in terms:
        match |= Q(_title_text__contains=term) | Q(_body_text__contains=term)
    return match


def _ranked_article_queryset(organization_id: uuid.UUID, *, query: str):
    """The ranked article-recall queryset, uncapped (the query-plan probe).

    Same row universe and ranking as :func:`recall_article_candidates`:
    current revisions of active, non-tombstoned, member-saved articles,
    matching the whole phrase or any term, ordered phrase hit first, then
    distinct matched terms, then a title hit above a body-only hit, then
    the deterministic key. A query with no usable term keeps the
    whole-phrase match with deterministic order. Returned uncapped so the
    cap can never displace a better row, and so the query-plan test can
    EXPLAIN the exact ranked SQL.
    """
    # Deferred import: lifecycle imports this module for the read-path
    # integration, so importing the tokenizer here keeps the cycle closed
    # at call time instead of at module load.
    from .lifecycle import _recall_terms

    alias = current_tenant_db_alias()
    phrase = str(query or "").strip().lower()
    if not phrase:
        return KnowledgeRevision.objects.using(alias).none()
    base = (
        KnowledgeRevision.objects.using(alias)
        .filter(
            organization_id=organization_id,
            id__in=_active_article_objects(organization_id).values("current_revision_id"),
        )
        .exclude(knowledge_object__source_ref__in=_hidden_slugs(organization_id))
        .filter(~Exists(_agent_saved_receipts(organization_id)))
        .select_related("knowledge_object")
    )
    terms = _recall_terms(phrase)
    phrase_match = Q(_title_text__contains=phrase) | Q(_body_text__contains=phrase)
    if not terms:
        # No usable term: exactly the Slice 1 fallback — whole-phrase match
        # only, deterministic order. Every matched row is a phrase hit.
        return (
            annotate_article_text(base)
            .filter(phrase_match)
            .annotate(
                _recall_phrase_hit=Value(1, output_field=IntegerField()),
                _recall_terms_matched=Value(0, output_field=IntegerField()),
                _recall_title_hit=Case(
                    When(_title_text__contains=phrase, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                ),
            )
            .order_by("knowledge_object__source_ref", "id")
        )
    match = _article_text_match(phrase, terms)
    term_conditions = []
    title_conditions = Q(_title_text__contains=phrase)
    for term in terms:
        term_match = Q(_title_text__contains=term) | Q(_body_text__contains=term)
        match |= term_match
        term_conditions.append(
            Case(When(term_match, then=Value(1)), default=Value(0), output_field=IntegerField())
        )
        title_conditions |= Q(_title_text__contains=term)
    phrase_hit = Case(
        When(phrase_match, then=Value(1)),
        default=Value(0),
        output_field=IntegerField(),
    )
    terms_matched = term_conditions[0]
    for condition in term_conditions[1:]:
        terms_matched = terms_matched + condition
    title_hit = Case(
        When(title_conditions, then=Value(1)),
        default=Value(0),
        output_field=IntegerField(),
    )
    return (
        annotate_article_text(base)
        .filter(match)
        .annotate(
            _recall_phrase_hit=phrase_hit,
            _recall_terms_matched=terms_matched,
            _recall_title_hit=title_hit,
        )
        .order_by(
            "-_recall_phrase_hit",
            "-_recall_terms_matched",
            "-_recall_title_hit",
            "knowledge_object__source_ref",
            "id",
        )
    )


def recall_article_candidates(
    *,
    organization_id: uuid.UUID,
    query: str,
    max_candidates: int = ARTICLE_MAX_CANDIDATES,
) -> list[ArticleCandidate]:
    """Ranked article recall: current revisions of active articles only.

    :func:`_ranked_article_queryset` sliced at ``max_candidates`` and mapped
    to candidates with their recall-derived selection weights. The query
    with no usable term keeps the whole-phrase match; ranking ran in SQL
    before the slice, so the cap can never displace a better row.
    """
    phrase = str(query or "").strip().lower()
    if not phrase or max_candidates <= 0:
        return []
    rows = list(_ranked_article_queryset(organization_id, query=query)[:max_candidates])
    # ``term_count`` comes from the tokenizer over the same phrase, so the
    # weight share stays honest without re-deriving it in SQL.
    from .lifecycle import _recall_terms

    term_count = len(_recall_terms(phrase))
    return [
        _candidate_from_row(
            row,
            phrase_hit=bool(row._recall_phrase_hit),
            terms_matched=int(row._recall_terms_matched),
            term_count=term_count,
        )
        for row in rows
    ]


def _candidate_from_row(
    row: KnowledgeRevision,
    *,
    phrase_hit: bool,
    terms_matched: int,
    term_count: int,
) -> ArticleCandidate:
    """Build one candidate plus its recall-derived selection weight.

    The weight comes from recall, never from the judge: a phrase hit is
    1.0, a term-only row carries the share of query terms it matched, and
    the title only affects order (a title hit is not a weight claim).
    """
    payload = row.payload if isinstance(row.payload, Mapping) else {}
    slug = str(row.knowledge_object.source_ref)
    if phrase_hit:
        weight = 1.0
    elif term_count:
        weight = round(terms_matched / term_count, 3)
    else:
        weight = 0.0
    return ArticleCandidate(
        ref=article_subject_key(slug),
        subject_slug=slug,
        title=str(payload.get("title") or slug),
        body=str(payload.get("body") or ""),
        revision_number=int(row.revision_number),
        saved_at=row.observed_at,
        selection_weight=weight,
    )


def article_context_item(candidate: ArticleCandidate) -> dict[str, Any]:
    """The pinned ``articles`` item. No intake identity, ever.

    Exactly the PRD Slice 1B fields plus the trust label. A recursive scan
    of this shape finds no ``KnowledgeObject``/``KnowledgeRevision`` id, no
    ``current_revision_id`` and no foreign-key value.
    """
    return {
        "article_ref": candidate.ref,
        "subject_slug": candidate.subject_slug,
        "title": candidate.title,
        "excerpt": _excerpt(candidate.body),
        "epistemic_class": ARTICLE_EPISTEMIC_CLASS,
        "trust": ARTICLE_TRUST,
        "revision_number": candidate.revision_number,
        "saved_at": candidate.saved_at.isoformat(),
        "href": article_href(candidate.subject_slug),
        "selection_weight": candidate.selection_weight,
    }


def _article_tokens(item: Mapping[str, Any]) -> int:
    """Token cost of one article item, on the claims formula (bytes/4)."""
    return math.ceil(len(_canonical_json([dict(item)]).encode("utf-8")) / 4)


def select_articles(
    candidates: Sequence[ArticleCandidate],
    *,
    max_context_tokens: int,
    tokens_used_by_claims: int,
) -> tuple[list[dict[str, Any]], int, int]:
    """Budget the article section after claims are budgeted first.

    Returns ``(items, tokens_spent, articles_omitted)``. Articles may use at
    most ``ARTICLE_TOKEN_SHARE`` of ``max_context_tokens`` and the read must
    stay inside ``max_context_tokens`` overall, so claims already near the
    cap leave little or nothing for articles. At most
    ``ARTICLE_MAX_RETURNED`` items return. Everything left out is counted,
    never dropped silently.
    """
    items: list[dict[str, Any]] = []
    tokens_spent = 0
    omitted = 0
    share_cap = math.floor(max_context_tokens * ARTICLE_TOKEN_SHARE)
    for candidate in candidates[:ARTICLE_MAX_RETURNED]:
        item = article_context_item(candidate)
        proposed = _article_tokens(item)
        if (
            tokens_spent + proposed > share_cap
            or tokens_used_by_claims + tokens_spent + proposed > max_context_tokens
        ):
            omitted += 1
            continue
        tokens_spent += proposed
        items.append(item)
    omitted += max(0, len(candidates) - ARTICLE_MAX_RETURNED)
    return items, tokens_spent, omitted


def merge_article_judge_block(
    judge_block: dict[str, Any] | None,
    article_outcome_metadata: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Fold the article rerank outcome into the read's ``judge`` block.

    The PRD 5.4 block stays the claim step's block byte-identical for every
    read without articles. When the article section ran its judge step, one
    additive ``articles`` sub-block records its own status, skip reason,
    calls, latency, input tokens and effect, so a read's receipts stay one
    honest judge record for one read with one deadline.
    """
    if article_outcome_metadata is None:
        return judge_block
    if judge_block is None:
        return dict(article_outcome_metadata)
    return {**judge_block, "articles": dict(article_outcome_metadata)}


__all__ = [
    "ARTICLES_FLAG",
    "ARTICLE_EPISTEMIC_CLASS",
    "ARTICLE_EXCERPT_CHARS",
    "ARTICLE_MAX_CANDIDATES",
    "ARTICLE_MAX_RETURNED",
    "ARTICLE_TOKEN_SHARE",
    "ARTICLE_TRUST",
    "ArticleCandidate",
    "article_context_item",
    "article_href",
    "articles_in_context_enabled",
    "merge_article_judge_block",
    "recall_article_candidates",
    "select_articles",
]


# This operation is intentionally separate from accepted-only prepare_context.
SELECTED_DOCUMENT_POLICY = "user-requested-selected-document.v1"


class _DocumentValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class DocumentDimensions(_DocumentValue):
    include: dict[str, list[str]]
    exclude: dict[str, list[str]]
    inherit_unscoped: bool


class DocumentSources(_DocumentValue):
    eligible: list[str]
    required: list[str]
    suppressed: list[str]
    weights: dict[str, float]


class DocumentConflicts(_DocumentValue):
    on_unresolved: Literal["return_partial", "deny", "interrupt_for_review"]
    precedence: list[str]


class DocumentLens(_DocumentValue):
    schema_version: Literal["context-profile-lens.v1"]
    dimensions: DocumentDimensions
    sources: DocumentSources
    conflicts: DocumentConflicts


class DocumentBudgets(_DocumentValue):
    max_objects: int = Field(gt=0, le=100)
    max_depth: int = Field(ge=0, le=3)
    max_live_reads: int = Field(gt=0, le=20)
    max_latency_ms: int = Field(gt=0, le=30000)
    max_cost_usd: float = Field(gt=0, le=10)
    max_context_tokens: int = Field(gt=0, le=12000)


class DocumentEvidencePolicy(_DocumentValue):
    accepted_only: Literal[True]
    include_predictions: Literal[False]


class SelectedDocumentProfile(_DocumentValue):
    """Complete normalized selector output, never an article ACL."""

    interface_identity: Literal["organization_knowledge.knowledge.operational-context"]
    version: Literal["v1"]
    operation: Literal["prepare_context"]
    intent: str
    evidence_policy: DocumentEvidencePolicy
    time_horizon_seconds: int = Field(gt=0)
    budgets: DocumentBudgets
    source_weights: dict[str, float]
    context_profile_key: str = Field(min_length=1)
    context_profile_revision: int = Field(gt=0)
    source_weights_snapshot: dict[str, float]
    selection_lens: DocumentLens
    checksum: str = Field(pattern=r"^[a-f0-9]{64}$")


@dataclass(frozen=True)
class SelectedDocumentRequest:
    """Issued by the persisted-run owner; never deserialized from tool arguments.

    Callbacks re-read the current owner state, inside each short read decision.
    They cannot widen the originally bound profile or selected subject.
    """

    organization_id: uuid.UUID
    initiating_user_id: str
    run_id: str
    user_message_id: str
    subject_key: str
    profile: SelectedDocumentProfile
    revalidate_profile: Callable[[], SelectedDocumentProfile | None]
    revalidate_selection: Callable[[], bool]
    context_receipt_id: str = ""
    policy_version: str = SELECTED_DOCUMENT_POLICY


class DocumentReceipt(_DocumentValue):
    receipt_id: str
    request_id: str


class DocumentRefusal(_DocumentValue):
    status: Literal["denied", "pending_review", "missing", "stale", "policy_unavailable"]
    reason: str


class DocumentRead(_DocumentValue):
    status: Literal["admitted"] = "admitted"
    subject_key: str
    title: str
    body: str
    revision_number: int
    href: str
    epistemic_class: Literal["authored"] = "authored"
    trust: Literal["authored_unreviewed"] = "authored_unreviewed"
    next_offset: int | None
    content: str
    start_line: int
    end_line: int
    total_lines: int
    output_budget_bytes: int
    receipt: DocumentReceipt


class DocumentWindow(_DocumentValue):
    content: str
    start_line: int
    end_line: int
    total_lines: int
    next_offset: int | None
    output_budget_bytes: int


def selected_document_window(
    content: str, *, path: str, offset: int, limit: int, max_bytes: int
) -> DocumentWindow | None:
    """Budget the installed read_file representation, not raw Markdown bytes.

    The full virtual file has stable header/body coordinates. Reserve the exact
    installed truncation banner and pagination notice too, so a downstream
    smaller token limit cannot increase output beyond the charged allowance.
    This is conservative accounting; no dependency-private cap is assumed.
    """
    from deepagents.backends.protocol import ReadResult
    from deepagents.backends.utils import (
        create_file_data,
        slice_read_response,
        format_content_with_line_numbers,
    )
    from deepagents.middleware.filesystem import _remaining_lines_notice, READ_FILE_TRUNCATION_MSG

    data = create_file_data(content)
    available = len(content.splitlines()) - offset
    if available <= 0:
        return None
    low, high = 1, min(limit, available)
    selected = None
    while low <= high:
        count = (low + high) // 2
        page = slice_read_response(data, offset, count)
        raw = page.file_data["content"]
        numbered = format_content_with_line_numbers(raw, start_line=page.start_line)
        notice = _remaining_lines_notice(page)
        # A truncated prefix can gain a notice even when the full window is EOF.
        prefix_notice = max(
            (
                len(
                    _remaining_lines_notice(
                        ReadResult(
                            start_line=page.start_line,
                            end_line=end,
                            next_offset=end,
                            total_lines=page.total_lines,
                        )
                    ).encode("utf-8")
                )
                for end in range(page.start_line, page.end_line + 1)
            ),
            default=0,
        )
        charged = (
            len(numbered.encode("utf-8"))
            + len(READ_FILE_TRUNCATION_MSG.format(file_path=path).encode("utf-8"))
            + max(len(notice.encode("utf-8")), prefix_notice)
        )
        if charged <= max_bytes:
            selected = DocumentWindow(
                content=raw,
                start_line=page.start_line,
                end_line=page.end_line,
                total_lines=page.total_lines,
                next_offset=page.next_offset,
                output_budget_bytes=charged,
            )
            low = count + 1
        else:
            high = count - 1
    return selected


DocumentResult = DocumentRead | DocumentRefusal


def _document_authority(
    context: KnowledgeRequestContext, request: SelectedDocumentRequest
) -> LinkedMembershipAuthority | DocumentRefusal:
    from users.command_center_service import (
        find_command_center_organization_by_id,
        find_command_center_user_by_id,
        resolve_active_membership_authority,
    )

    if (
        request.organization_id != context.organization_id
        or not request.initiating_user_id
        or not request.run_id
        or not request.user_message_id
    ):
        return DocumentRefusal(status="denied", reason="initiating_member_required")
    if request.policy_version != SELECTED_DOCUMENT_POLICY:
        return DocumentRefusal(status="policy_unavailable", reason="operation_binding_unavailable")
    organization = find_command_center_organization_by_id(str(context.organization_id))
    actor = find_command_center_user_by_id(request.initiating_user_id)
    authority = resolve_active_membership_authority(organization=organization, actor=actor)
    if authority is None:
        return DocumentRefusal(status="denied", reason="initiating_member_required")
    if not articles_in_context_enabled(context):
        return DocumentRefusal(status="denied", reason="articles_disabled")
    if not request.revalidate_selection():
        return DocumentRefusal(status="stale", reason="selected_request_changed")
    current = request.revalidate_profile()
    if current is None:
        return DocumentRefusal(status="policy_unavailable", reason="profile_unavailable")
    if current != request.profile:
        return DocumentRefusal(status="stale", reason="profile_changed")
    lens = current.selection_lens
    if not lens.dimensions.inherit_unscoped:
        return DocumentRefusal(status="denied", reason="unscoped_authored_content_excluded")
    if (
        lens.sources.eligible
        or lens.sources.required
        or lens.sources.suppressed
        or any(
            weight <= 0
            for weights in (
                lens.sources.weights,
                current.source_weights,
                current.source_weights_snapshot,
            )
            for weight in weights.values()
        )
    ):
        return DocumentRefusal(
            status="policy_unavailable", reason="authored_source_mapping_unavailable"
        )
    return authority


def _read_selected_document(
    context: KnowledgeRequestContext,
    request: SelectedDocumentRequest | None,
    *,
    offset: int = 0,
    limit: int = 2000,
    expected_revision: int | None = None,
    max_bytes: int = 48000,
    max_latency_ms: int | None = None,
    observe: Callable[[DocumentRead, _SelectedRevisionIdentity], None] | None = None,
) -> DocumentResult:
    """Authorize and read one current revision, revalidating every continuation.

    The object lock serializes publication/deletion. Native authority, flag and
    owner policy are read again after body assembly: changes during that unit
    refuse disclosure. The decision ends before returning to the model.
    """
    from .wiki_articles import _read_selected_revision

    _validate_context(context, write=False)
    if request is None:
        return DocumentRefusal(status="policy_unavailable", reason="operation_binding_unavailable")
    if offset < 0 or limit < 1 or max_bytes < 1 or (offset and expected_revision is None):
        return DocumentRefusal(status="stale", reason="invalid_continuation")
    try:
        latency_limit = _document_latency_limit(request.profile, max_latency_ms)
    except ValueError:
        return DocumentRefusal(
            status="policy_unavailable", reason="document_latency_budget_exhausted"
        )
    alias = current_tenant_db_alias()
    started = time.monotonic()
    with (
        transaction.atomic(using=alias),
        _document_statement_timeout(alias, latency_limit) as effective_limit,
    ):
        _bind_database_scope(context, using=alias)

        bound_request = request

        def revalidate() -> LinkedMembershipAuthority | DocumentRefusal:
            authority = _document_authority(context, bound_request)
            if (time.monotonic() - started) * 1000 > effective_limit:
                return DocumentRefusal(
                    status="policy_unavailable", reason="document_latency_budget_exhausted"
                )
            return authority

        authority = revalidate()
        result = (
            authority
            if isinstance(authority, DocumentRefusal)
            else _read_selected_revision(
                context,
                request,
                authority=authority,
                offset=offset,
                limit=min(limit, 2000),
                expected_revision=expected_revision,
                max_bytes=min(max_bytes, request.profile.budgets.max_context_tokens * 4),
                revalidate=revalidate,
                observe=observe,
            )
        )
        if isinstance(result, DocumentRefusal):
            from .services import _create_receipt

            _create_receipt(
                replace(context, request_id=f"selected-document:{uuid.uuid4()}"),
                operation="selected_document_read",
                status=KnowledgeAccessReceipt.Status.DENIED,
                metadata={
                    "decision": result.status,
                    "reason": result.reason,
                    "original_request_id": context.request_id,
                    "policy_version": request.policy_version,
                    "run_id": request.run_id,
                    "user_message_id": request.user_message_id,
                    "initiating_user_id": request.initiating_user_id,
                    "executor": context.actor_id,
                    "subject_key": request.subject_key,
                    "profile_key": request.profile.context_profile_key,
                    "profile_revision": request.profile.context_profile_revision,
                    "profile_digest": request.profile.checksum,
                    "context_receipt_id": request.context_receipt_id,
                },
            )
        return result


def _document_latency_limit(profile: SelectedDocumentProfile, maximum: int | None) -> int:
    if maximum is not None and (type(maximum) is not int or maximum <= 0):
        raise ValueError("remaining document latency must be a positive integer")
    return min(profile.budgets.max_latency_ms, maximum or profile.budgets.max_latency_ms)


def _statement_timeout_ms(value: str) -> int:
    match = re.fullmatch(r"(\d+)\s*(ms|s|min|h|d)?", value)
    if match is None:
        raise ValueError("unrecognized PostgreSQL statement_timeout")
    return (
        int(match[1])
        * {None: 1, "ms": 1, "s": 1000, "min": 60000, "h": 3600000, "d": 86400000}[match[2]]
    )


@contextmanager
def _document_statement_timeout(alias: str, maximum: int) -> Iterator[int]:
    connection = connections[alias]
    previous = None
    effective = maximum
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('statement_timeout')")
            previous = cursor.fetchone()[0]
            prior_ms = _statement_timeout_ms(previous)
            effective = min(maximum, prior_ms) if prior_ms else maximum
            cursor.execute("SELECT set_config('statement_timeout', %s, true)", [str(effective)])
    try:
        yield effective
    finally:
        if previous is not None and not connection.needs_rollback:
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('statement_timeout', %s, true)", [previous])


def read_selected_document(
    context: KnowledgeRequestContext,
    request: SelectedDocumentRequest | None,
    *,
    offset: int = 0,
    limit: int = 2000,
    expected_revision: int | None = None,
    max_bytes: int = 48000,
    max_latency_ms: int | None = None,
) -> DocumentResult:
    """Fresh Policy A decision; optional caller limits can only narrow it."""
    return _read_selected_document(
        context,
        request,
        offset=offset,
        limit=limit,
        expected_revision=expected_revision,
        max_bytes=max_bytes,
        max_latency_ms=max_latency_ms,
    )


@dataclass(frozen=True)
class _SelectedRevisionIdentity:
    object_id: uuid.UUID
    revision_id: uuid.UUID
    revision_number: int
    membership_id: str


def _document_request_key(request: SelectedDocumentRequest) -> tuple[str, ...]:
    return (
        str(request.organization_id),
        request.initiating_user_id,
        request.run_id,
        request.user_message_id,
        request.subject_key,
        request.policy_version,
        request.profile.model_dump_json(),
        request.context_receipt_id,
    )


@dataclass(frozen=True, slots=True, init=False, repr=False, eq=False)
class CompleteBriefSourceBinding:
    """An episode's observed complete body, never a reusable authorization."""

    subject_key: str
    title: str
    href: str
    revision_number: int
    content_hash: str
    receipts: tuple[DocumentReceipt, ...]
    total_lines: int
    window_count: int
    output_budget_bytes: int
    _identity: _SelectedRevisionIdentity
    _request_key: tuple[str, ...]

    def __init__(self) -> None:
        raise TypeError("complete bindings are issued only by actual selected-document reads")


@dataclass(frozen=True)
class _DocumentProgress:
    request_key: tuple[str, ...]
    identity: _SelectedRevisionIdentity
    title: str
    href: str
    body: str
    next_offset: int | None
    total_lines: int
    receipts: tuple[DocumentReceipt, ...]
    output_budget_bytes: int


class SelectedDocumentBindingEpisode:
    """Empty server-owned read state; only the private reader can populate it.

    The runtime attaches this to its existing budget, checks its scope identity,
    and invalidates on any budget settlement failure before exposing a binding.
    """

    def __init__(
        self,
        *,
        organization_id: uuid.UUID,
        initiating_user_id: str,
        session_id: uuid.UUID,
        episode_id: str,
        budget_identity: object,
        selection_digest: str,
    ) -> None:
        if (
            not isinstance(organization_id, uuid.UUID)
            or not isinstance(session_id, uuid.UUID)
            or not initiating_user_id
            or not episode_id
            or re.fullmatch(r"[a-f0-9]{64}", selection_digest) is None
        ):
            raise ValueError("server episode identity and selection digest are required")
        self._organization_id = organization_id
        self._initiating_user_id = initiating_user_id
        self._session_id = session_id
        self._episode_id = episode_id
        self._budget_identity = budget_identity
        self._selection_digest = selection_digest
        self._progress: dict[str, _DocumentProgress] = {}
        self._completed: dict[str, CompleteBriefSourceBinding] = {}
        self._closed = False

    @property
    def organization_id(self) -> uuid.UUID:
        return self._organization_id

    @property
    def initiating_user_id(self) -> str:
        return self._initiating_user_id

    @property
    def session_id(self) -> uuid.UUID:
        return self._session_id

    @property
    def episode_id(self) -> str:
        return self._episode_id

    @property
    def budget_identity(self) -> object:
        return self._budget_identity

    @property
    def selection_digest(self) -> str:
        return self._selection_digest

    def binding_for(self, subject_key: str) -> CompleteBriefSourceBinding | None:
        return None if self._closed else self._completed.get(subject_key)

    def invalidate(self, subject_keys: tuple[str, ...]) -> None:
        for subject in subject_keys:
            self._progress.pop(subject, None)
            self._completed.pop(subject, None)

    def close(self) -> None:
        self._progress.clear()
        self._completed.clear()
        self._closed = True

    def _request_matches(
        self, context: KnowledgeRequestContext, request: SelectedDocumentRequest
    ) -> bool:
        return (
            not self._closed
            and context.organization_id == self._organization_id == request.organization_id
            and request.initiating_user_id == self._initiating_user_id
        )

    def _matches(
        self,
        context: KnowledgeRequestContext,
        request: SelectedDocumentRequest,
        binding: CompleteBriefSourceBinding,
    ) -> bool:
        return (
            self._request_matches(context, request)
            and type(binding) is CompleteBriefSourceBinding
            and self._completed.get(request.subject_key) is binding
            and binding._request_key == _document_request_key(request)
        )

    def _record_window(
        self,
        context: KnowledgeRequestContext,
        request: SelectedDocumentRequest,
        page: DocumentRead,
        identity: _SelectedRevisionIdentity,
        *,
        offset: int,
    ) -> None:
        subject = request.subject_key
        previous = self._progress.get(subject)
        key = _document_request_key(request)
        valid = (
            self._request_matches(context, request)
            and page.subject_key == subject
            and page.revision_number == identity.revision_number
            and page.start_line == offset + 1
            and offset < page.end_line <= page.total_lines
            and (
                (page.next_offset is None and page.end_line == page.total_lines)
                or (page.next_offset == page.end_line and page.end_line < page.total_lines)
            )
            and (
                (previous is None and offset == 0 and subject not in self._completed)
                or (
                    previous is not None
                    and previous.next_offset == offset
                    and previous.request_key == key
                    and previous.identity == identity
                    and previous.title == page.title
                    and previous.href == page.href
                    and previous.total_lines == page.total_lines
                )
            )
        )
        if not valid:
            self.invalidate((subject,))
            raise ValueError("selected-document coverage or binding changed")
        progress = _DocumentProgress(
            request_key=key,
            identity=identity,
            title=page.title,
            href=page.href,
            body=(previous.body if previous else "") + page.body,
            next_offset=page.next_offset,
            total_lines=page.total_lines,
            receipts=(previous.receipts if previous else ()) + (page.receipt,),
            output_budget_bytes=(previous.output_budget_bytes if previous else 0)
            + page.output_budget_bytes,
        )
        if page.next_offset is not None:
            self._progress[subject] = progress
            return
        binding = object.__new__(CompleteBriefSourceBinding)
        for name, value in (
            ("subject_key", subject),
            ("title", page.title),
            ("href", page.href),
            ("revision_number", page.revision_number),
            ("content_hash", hashlib.sha256(progress.body.encode("utf-8")).hexdigest()),
            ("receipts", progress.receipts),
            ("total_lines", page.total_lines),
            ("window_count", len(progress.receipts)),
            ("output_budget_bytes", progress.output_budget_bytes),
            ("_identity", identity),
            ("_request_key", key),
        ):
            object.__setattr__(binding, name, value)
        self._completed[subject] = binding
        self._progress.pop(subject, None)


def read_selected_document_for_binding(
    context: KnowledgeRequestContext,
    request: SelectedDocumentRequest,
    *,
    episode: SelectedDocumentBindingEpisode,
    offset: int = 0,
    limit: int = 2000,
    expected_revision: int | None = None,
    max_bytes: int,
    max_latency_ms: int,
) -> DocumentResult:
    """Observe actual reads; never accept a caller-created DocumentRead as proof."""
    observed: list[tuple[DocumentRead, _SelectedRevisionIdentity]] = []
    subject = request.subject_key
    try:
        if type(max_latency_ms) is not int or max_latency_ms <= 0:
            episode.invalidate((subject,))
            return DocumentRefusal(
                status="policy_unavailable", reason="document_latency_budget_exhausted"
            )
        if not episode._request_matches(context, request):
            episode.invalidate((subject,))
            return DocumentRefusal(status="stale", reason="document_episode_changed")
        previous = episode._progress.get(subject)
        if (
            offset != (previous.next_offset if previous else 0)
            or (previous is not None and expected_revision != previous.identity.revision_number)
            or episode.binding_for(subject) is not None
        ):
            episode.invalidate((subject,))
            return DocumentRefusal(status="stale", reason="invalid_continuation")
        result = _read_selected_document(
            context,
            request,
            offset=offset,
            limit=limit,
            expected_revision=expected_revision,
            max_bytes=max_bytes,
            max_latency_ms=max_latency_ms,
            observe=lambda page, identity: observed.append((page, identity)),
        )
        if isinstance(result, DocumentRefusal):
            episode.invalidate((subject,))
            return result
        if len(observed) != 1 or observed[0][0] is not result:
            raise ValueError("actual selected-document observation is missing")
        episode._record_window(context, request, result, observed[0][1], offset=offset)
        return result
    except BaseException:
        episode.invalidate((subject,))
        raise


class DocumentBindingValidation(_DocumentValue):
    subject_key: str
    revision_number: int
    content_hash: str
    read_receipts: tuple[DocumentReceipt, ...]


class DocumentBindingBatchRead(_DocumentValue):
    status: Literal["admitted"] = "admitted"
    validated: tuple[DocumentBindingValidation, ...]
    receipt: DocumentReceipt
    object_count: int
    output_budget_bytes: int
    elapsed_ms: float


class DocumentBindingBatchRefusal(_DocumentValue):
    status: Literal["denied", "pending_review", "missing", "stale", "policy_unavailable"]
    reason: str
    receipt: DocumentReceipt | None
    object_count: int
    output_budget_bytes: int
    elapsed_ms: float


DocumentBindingBatchResult = DocumentBindingBatchRead | DocumentBindingBatchRefusal


class _SelectedDocumentMetadata(_DocumentValue):
    subject_key: str
    object_id: uuid.UUID
    revision_id: uuid.UUID | None
    revision_number: int | None
    status: str
    deleted: bool
    tombstoned: bool
    agent_saved: bool


def _metadata_bytes(rows: tuple[_SelectedDocumentMetadata, ...]) -> int:
    return len(
        json.dumps(
            [row.model_dump(mode="json") for row in rows],
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    )


def _charge_batch_result(
    result: DocumentBindingBatchResult,
    *,
    metadata_bytes: int,
) -> DocumentBindingBatchResult:
    # Fixed point includes the byte-count digits themselves in the actual result.
    while True:
        size = metadata_bytes + len(result.model_dump_json().encode("utf-8"))
        if size == result.output_budget_bytes:
            return result
        result = result.model_copy(update={"output_budget_bytes": size})


def _metadata_refusal(
    rows: tuple[_SelectedDocumentMetadata, ...],
    bindings: tuple[CompleteBriefSourceBinding, ...],
) -> DocumentRefusal | None:
    by_subject = {row.subject_key: row for row in rows}
    for binding in bindings:
        row = by_subject.get(binding.subject_key)
        if (
            row is None
            or row.status != "active"
            or row.deleted
            or row.tombstoned
            or row.revision_id is None
            or row.revision_number is None
        ):
            return DocumentRefusal(status="missing", reason="document_unavailable")
        if row.agent_saved:
            return DocumentRefusal(status="pending_review", reason="current_revision_agent_saved")
        if (
            row.object_id != binding._identity.object_id
            or row.revision_id != binding._identity.revision_id
            or row.revision_number != binding.revision_number
        ):
            return DocumentRefusal(status="stale", reason="document_revision_changed")
    return None


def _binding_invalidation_subjects(
    requests: tuple[SelectedDocumentRequest, ...],
    bindings: tuple[CompleteBriefSourceBinding, ...],
) -> tuple[str, ...]:
    """Cleanup must not invoke foreign properties or mask the original failure."""
    subjects: set[str] = set()
    for value in (*requests, *bindings):
        if type(value) not in (SelectedDocumentRequest, CompleteBriefSourceBinding):
            continue
        try:
            subject = object.__getattribute__(value, "subject_key")
        except AttributeError:
            continue
        if type(subject) is str:
            subjects.add(subject)
    return tuple(sorted(subjects))


def revalidate_selected_document_bindings(
    context: KnowledgeRequestContext,
    requests: tuple[SelectedDocumentRequest, ...],
    bindings: tuple[CompleteBriefSourceBinding, ...],
    *,
    episode: SelectedDocumentBindingEpisode,
    max_bytes: int,
    max_latency_ms: int,
) -> DocumentBindingBatchResult:
    """One fresh metadata operation; caller owns budget and outer mutation commit.

    The returned receipt is audit only. Runtime must settle this operation before
    allowing the domain mutation and invalidate these bindings if settlement fails.
    """
    from .services import _create_receipt
    from .wiki_articles import _locked_selected_document_metadata, article_subject_key, page_slug

    started = time.monotonic()
    invalidation_subjects = _binding_invalidation_subjects(requests, bindings)
    rows: tuple[_SelectedDocumentMetadata, ...] = ()

    def refusal_result(refusal: DocumentRefusal) -> DocumentBindingBatchRefusal:
        episode.invalidate(invalidation_subjects)
        return DocumentBindingBatchRefusal(
            status=refusal.status,
            reason=refusal.reason,
            receipt=None,
            object_count=len(rows),
            output_budget_bytes=0,
            elapsed_ms=(time.monotonic() - started) * 1000,
        )

    try:
        subjects = tuple(request.subject_key for request in requests)
        _validate_context(context, write=False)
        if (
            not requests
            or len(requests) != len(bindings)
            or len(set(subjects)) != len(subjects)
            or any(type(binding) is not CompleteBriefSourceBinding for binding in bindings)
            or {binding.subject_key for binding in bindings} != set(subjects)
        ):
            return _charge_batch_result(
                refusal_result(
                    DocumentRefusal(
                        status="stale",
                        reason="document_binding_set_changed",
                    )
                ),
                metadata_bytes=0,
            )
        by_subject = {binding.subject_key: binding for binding in bindings}
        if any(
            not episode._matches(context, request, by_subject[request.subject_key])
            or article_subject_key(page_slug(request.subject_key)) != request.subject_key
            for request in requests
        ):
            return _charge_batch_result(
                refusal_result(
                    DocumentRefusal(
                        status="stale",
                        reason="document_episode_changed",
                    )
                ),
                metadata_bytes=0,
            )
        if (
            type(max_bytes) is not int
            or max_bytes <= 0
            or len(subjects) > min(request.profile.budgets.max_objects for request in requests)
        ):
            return _charge_batch_result(
                refusal_result(
                    DocumentRefusal(
                        status="policy_unavailable",
                        reason="document_metadata_budget_exhausted",
                    )
                ),
                metadata_bytes=0,
            )
        try:
            if type(max_latency_ms) is not int or max_latency_ms <= 0:
                raise ValueError("remaining batch latency must be a positive integer")
            latency_limit = min(
                _document_latency_limit(request.profile, max_latency_ms) for request in requests
            )
        except ValueError:
            return _charge_batch_result(
                refusal_result(
                    DocumentRefusal(
                        status="policy_unavailable",
                        reason="document_latency_budget_exhausted",
                    )
                ),
                metadata_bytes=0,
            )
        byte_limit = min(
            max_bytes, *(request.profile.budgets.max_context_tokens * 4 for request in requests)
        )
        alias = current_tenant_db_alias()
        if not connections[alias].in_atomic_block:
            return _charge_batch_result(
                refusal_result(
                    DocumentRefusal(
                        status="policy_unavailable",
                        reason="document_mutation_transaction_required",
                    )
                ),
                metadata_bytes=0,
            )
        with (
            transaction.atomic(using=alias),
            _document_statement_timeout(alias, latency_limit) as effective_limit,
        ):
            if connections[alias].vendor == "postgresql":
                with connections[alias].cursor() as cursor:
                    cursor.execute("SELECT current_setting('app.org_id', true)")
                    bound_org = cursor.fetchone()[0]
                if bound_org and bound_org != str(context.organization_id):
                    return _charge_batch_result(
                        refusal_result(
                            DocumentRefusal(
                                status="denied", reason="document_transaction_scope_mismatch"
                            )
                        ),
                        metadata_bytes=0,
                    )
            _bind_database_scope(context, using=alias)
            authorities: dict[str, LinkedMembershipAuthority] = {}
            refusal = None

            def current_authority(
                request: SelectedDocumentRequest,
            ) -> LinkedMembershipAuthority | DocumentRefusal:
                result = _document_authority(context, request)
                if (time.monotonic() - started) * 1000 > effective_limit:
                    return DocumentRefusal(
                        status="policy_unavailable", reason="document_latency_budget_exhausted"
                    )
                return result

            for request in requests:
                authority = current_authority(request)
                if isinstance(authority, DocumentRefusal):
                    refusal = authority
                    break
                if (
                    str(authority.membership_id)
                    != by_subject[request.subject_key]._identity.membership_id
                ):
                    refusal = DocumentRefusal(status="stale", reason="membership_changed")
                    break
                authorities[request.subject_key] = authority
            if refusal is None:
                rows = _locked_selected_document_metadata(context, tuple(sorted(subjects)))
                refusal = _metadata_refusal(rows, bindings)
            if refusal is None:
                for request in requests:
                    authority = current_authority(request)
                    if isinstance(authority, DocumentRefusal):
                        refusal = authority
                        break
                    if authority != authorities[request.subject_key]:
                        refusal = DocumentRefusal(status="stale", reason="membership_changed")
                        break
            receipt_context = replace(context, request_id=f"selected-document-batch:{uuid.uuid4()}")
            # Reserve the UUID-width reference for byte measurement. This is
            # never returned: _create_receipt below supplies the actual identity.
            receipt_ref = DocumentReceipt(
                receipt_id=str(uuid.UUID(int=0)), request_id=receipt_context.request_id
            )
            result: DocumentBindingBatchResult
            if refusal is None:
                result = DocumentBindingBatchRead(
                    validated=tuple(
                        DocumentBindingValidation(
                            subject_key=binding.subject_key,
                            revision_number=binding.revision_number,
                            content_hash=binding.content_hash,
                            read_receipts=binding.receipts,
                        )
                        for binding in bindings
                    ),
                    receipt=receipt_ref,
                    object_count=len(rows),
                    output_budget_bytes=0,
                    elapsed_ms=(time.monotonic() - started) * 1000,
                )
            else:
                result = refusal_result(refusal).model_copy(update={"receipt": receipt_ref})
            result = _charge_batch_result(result, metadata_bytes=_metadata_bytes(rows))
            if result.output_budget_bytes > byte_limit and isinstance(
                result, DocumentBindingBatchRead
            ):
                result = _charge_batch_result(
                    refusal_result(
                        DocumentRefusal(
                            status="policy_unavailable",
                            reason="document_metadata_budget_exhausted",
                        )
                    ).model_copy(update={"receipt": receipt_ref}),
                    metadata_bytes=_metadata_bytes(rows),
                )
            receipt = _create_receipt(
                receipt_context,
                operation="selected_document_bindings_validate",
                status=(
                    KnowledgeAccessReceipt.Status.SUCCEEDED
                    if isinstance(result, DocumentBindingBatchRead)
                    else KnowledgeAccessReceipt.Status.DENIED
                ),
                object_count=len(rows),
                latency_ms=int(result.elapsed_ms),
                metadata={
                    "decision": result.status,
                    "reason": (
                        result.reason if isinstance(result, DocumentBindingBatchRefusal) else ""
                    ),
                    "original_request_id": context.request_id,
                    "executor": context.actor_id,
                    "session_id": str(episode.session_id),
                    "episode_id": episode.episode_id,
                    "selection_digest": episode.selection_digest,
                    "documents": [
                        {
                            "subject_key": request.subject_key,
                            "policy_version": request.policy_version,
                            "run_id": request.run_id,
                            "user_message_id": request.user_message_id,
                            "initiating_user_id": request.initiating_user_id,
                            "profile_key": request.profile.context_profile_key,
                            "profile_revision": request.profile.context_profile_revision,
                            "profile_digest": request.profile.checksum,
                            "context_receipt_id": request.context_receipt_id,
                            "membership_id": by_subject[
                                request.subject_key
                            ]._identity.membership_id,
                            "object_id": str(by_subject[request.subject_key]._identity.object_id),
                            "revision_id": str(
                                by_subject[request.subject_key]._identity.revision_id
                            ),
                            "revision_number": by_subject[request.subject_key].revision_number,
                            "read_receipts": [
                                value.model_dump()
                                for value in by_subject[request.subject_key].receipts
                            ],
                        }
                        for request in requests
                    ],
                    "observed_metadata": [row.model_dump(mode="json") for row in rows],
                    "output_budget_bytes": result.output_budget_bytes,
                },
            )
            # _create_receipt owns UUID allocation. All UUID strings have fixed
            # width; using the actual reference does not expand the measured result.
            result = result.model_copy(
                update={
                    "receipt": DocumentReceipt(
                        receipt_id=str(receipt.id), request_id=receipt.request_id
                    ),
                }
            )
            # elapsed_ms records decision latency (also in the receipt); runtime
            # measures the whole call including receipt I/O and timeout restore.
            elapsed_ms = (time.monotonic() - started) * 1000
            if isinstance(result, DocumentBindingBatchRead) and (
                elapsed_ms > effective_limit or result.output_budget_bytes > byte_limit
            ):
                # Abort this savepoint so an elapsed/bytes refusal cannot leave a
                # succeeded audit decision. The outer mutation receives no grant.
                transaction.set_rollback(True, using=alias)
                return _charge_batch_result(
                    refusal_result(
                        DocumentRefusal(
                            status="policy_unavailable",
                            reason=(
                                "document_latency_budget_exhausted"
                                if elapsed_ms > effective_limit
                                else "document_metadata_budget_exhausted"
                            ),
                        )
                    ),
                    metadata_bytes=_metadata_bytes(rows),
                )
            return result
    except BaseException:
        episode.invalidate(invalidation_subjects)
        raise
