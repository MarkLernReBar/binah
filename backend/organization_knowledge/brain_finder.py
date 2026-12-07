"""Find in Brain: the Jev-judged entry points into the Brain for one question (ADR 0007).

The finder is the first step of agentic Brain retrieval. It does not answer the question and it
does not hand the model page text to answer from. It names the few pages worth opening, and the
agent then reads them through the ``/wiki`` mount and follows their links. There are no vectors:

* Recall is the library's own candidate retrieval (``library_candidates.collect`` and ``verify``)
  and its word ranker (``library_search.rank_library``). No new ranker, no index. A page the
  ranker's word-coverage cut drops still goes to the judge, after the ranked pages.
* Every candidate passes the existing page-read checks before anything sees it: ``verify`` applies
  the accepted-only and access-grant doors, and a native page also passes the Brain visibility
  check for the reader.
* One Jev request then orders the authorized candidates. The shared state is built here, from
  server rows only: ``{question, candidates: [{id, kind, title, head}]}``. It asks one noul
  question per candidate ("does this page help answer the question?") and one choice over the
  same ids. Fifteen nouls plus one choice is the 16-question limit of one request.
* Jev only orders and flags pages this module supplied. The model never supplies an id, and a
  page the judge did not see cannot enter the answer.

The whole step has one monotonic deadline. A judge that times out or skips returns the recall
order, labelled ``unjudged`` with its reason. An empty or weak result says so in ``guidance``.
"""

from __future__ import annotations

import concurrent.futures
import logging
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Literal

from django.db import connections
from django.db.models.functions import Substr
from pydantic import Field, PrivateAttr

from tenancy.connection_manager import current_tenant_db_alias

from task_outbox import paid_call_scope

from . import wiki_catalog_contracts as wire
from ._wiki_catalog_sources import enable_request_memo, identity_rows, read_leg
from ._wiki_catalog_windows import statement_expression
from .agent_fs import path_for_subject
from .judgment import (
    CLIENT,
    JEV_MODEL_PIN,
    MAX_QUESTIONS_PER_REQUEST,
    SKIP_BAD_RESPONSE,
    SKIP_TIMEOUT,
    ChoiceAnswer,
    ChoiceQuestion,
    JudgmentClient,
    NoulAnswer,
    NoulQuestion,
)
from .library_search import (
    MAX_QUERY_CHARS,
    LibraryDoc,
    Ranked,
    _docs_from_verified,
    plain_wikitext,
    rank_library,
    snippet_for,
)
from .services import KnowledgeRequestContext, KnowledgeServiceError, _validate_context

logger = logging.getLogger(__name__)

FINDER_JOB = "brain_find"

#: Allowance of one finder call: collection, authorization and judge together. Like every library
#: read's, it starts once the bound read leg is open: a cold leg must not spend it and return an
#: empty answer that claims to be complete
#: (``test_a_slow_cold_read_leg_does_not_consume_the_aria_reads_deadline``). The leg's own time is
#: reported as ``recall.leg_ms``. It is the sum of three shares: collection 0.9 s, authorization
#: ``FINDER_VERIFY_RESERVE_SECONDS`` and the judge ``FINDER_JUDGE_RESERVE_SECONDS``. Collection
#: keeps the 0.9 s it had under the old 1.5 s allowance, because on staging (W1 C-S9, build
#: 9433b03e214, 2026-11-11) it used all of it in each of three calls (932, 1,118 and 939 ms) and was
#: still incomplete; authorization then started with no time left and checked no page.
FINDER_DEADLINE_SECONDS = 1.9
#: The judge's share of the allowance. Recall stops early enough to leave this much.
FINDER_JUDGE_RESERVE_SECONDS = 0.6
#: Authorization's share. Collection stops this much before the recall deadline, so ``verify``
#: always runs on the best-ranked candidates instead of finding its deadline already spent. It is
#: one ``library_candidates.VERIFY_PAGE_MS`` bound (400 ms). The staging trace has no verification
#: time to measure from, because verification never ran there.
FINDER_VERIFY_RESERVE_SECONDS = 0.4
#: Time each verified page's bound leaves for the finder's own document read (statements and
#: docs), which runs before the judge. The library box's 500 ms reserve would starve a 0.9 s recall.
FINDER_DOCS_RESERVE_MS = 100
#: Below this much time left, the judge is not called; recall order returns as ``timeout``.
FINDER_MIN_JUDGE_SECONDS = 0.2
#: Candidates the judge sees: fifteen nouls and one choice fill one 16-question request.
FINDER_MAX_CANDIDATES = MAX_QUESTIONS_PER_REQUEST - 1
#: Entry points returned to the agent.
FINDER_MAX_ENTRIES = 8
#: Characters of page text one candidate carries into the judge's state.
FINDER_HEAD_CHARS = 400
#: Characters of the snippet that tells the agent why a page was chosen.
FINDER_WHY_CHARS = 200
#: Below this top score the answer is a weak match, and the guidance says so.
FINDER_WEAK_MATCH_SCORE = 0.5
#: Share of the order taken from the one best-page choice; the rest is the page's own noul.
FINDER_CHOICE_WEIGHT = 0.25
FINDER_PARALLEL_REQUESTS = 4

Kind = Literal["native", "entity", "article", "playbook", "motion_brief"]

#: The ``/wiki`` index kind of each library kind that the mount serves. Authored
#: articles require a selected-document binding (so they carry no mount path).
#: Org-visible accepted native Brain pages mount under ``/wiki/brain_pages/``
#: using their canonical ``brain:<uuid>`` subject key (team/role/private native
#: pages remain pathless because the ``/wiki`` mount runs under a system reader).
_WIKI_KIND: dict[str, str] = {
    "entity": "entity",
    "playbook": "playbook",
    "motion_brief": "motion_brief",
    "native": "brain_page",
}

GUIDANCE_JUDGED = (
    "Read the top 1 to 3 paths with read_file. Follow an outgoing link only if the answer needs "
    "it, and stop after 2 hops. Cite the page path and claim address exactly as the wiki shows them."
)
GUIDANCE_WEAK = (
    "Weak match; try other words or grep /wiki. Matching is by words: ask once more with other "
    "words for the same thing before you say the Brain has nothing."
)
GUIDANCE_EMPTY = (
    "No Brain page matched these words; try other words or grep /wiki. Matching is by words, not "
    "by meaning: ask once more with other words for the same thing (a page may say 'rival' where "
    "you said 'competitor') before you say the Brain has nothing."
)
GUIDANCE_INCOMPLETE_EMPTY = (
    "Recall did not finish and no page was confirmed; this does not establish "
    "that the Brain has no answer."
)
GUIDANCE_UNJUDGED = (
    "Unjudged: the judge did not answer ({reason}), so entries are in word-match order. "
    "Read the most likely 1 to 3 paths and check each one answers the question."
)
GUIDANCE_PATHLESS = (
    " An entry with no path is a Brain page outside /wiki; its why_snippet is all you can read."
)
GUIDANCE_INCOMPLETE = " Recall stopped early ({reason}), so a page may be missing."
#: Recall spent its time and confirmed no page. The words may well match (``matched`` says how
#: many pages did), so "nothing matched" would be false, and a call with other words gets the same
#: time on the same database. The guidance therefore says what happened once and asks for no retry.
#: It says "confirmed", not "checked": ``verify`` can read a page and refuse it
#: (``KnowledgeNotFound``), so 0 authorized does not always mean 0 read.
GUIDANCE_TIMED_OUT = (
    "Recall ran out of time: {matched} {pages} matched these words before it stopped, and none "
    "was confirmed, so this does not show that the Brain has nothing. Do not call find_in_brain "
    "again for this question; grep /wiki for one distinctive word, or say the Brain search timed "
    "out."
)
#: A weak match after recall spent its time: no retry either, for the same reason.
GUIDANCE_WEAK_TIMED_OUT = (
    "Weak match, and recall ran out of time ({confirmed} of {matched} matched {pages} confirmed). Read "
    "a path only if it answers the question; do not call find_in_brain again for this question."
)
GUIDANCE_NO_WORDS = (
    "The question has no searchable word (three or more letters); ask with the words a page "
    "would use, or grep /wiki."
)
_STOPPED_REASON = {"time_budget": "time budget spent", "bounded_read": "a bounded read was cut"}


class FinderEntry(wire.Closed):
    _slug: str | None = PrivateAttr(default=None)
    #: The ``/wiki`` path to read, or null for a page the mount does not serve.
    path: str | None
    subject_key: str
    title: str
    kind: Kind
    #: The judge's probability that the page helps answer the question; null when unjudged. The
    #: order also weighs the judge's one best-page choice, so scores need not descend.
    score: float | None
    why_snippet: str
    provenance: wire.BrainProvenanceBindingV1 | None = None
    canonical_question: str | None = None
    distilled_answer: str | None = None
    epistemic_status: str | None = None
    agent_rule: str | None = None
    purpose: str | None = None
    state_key: str | None = None
    conflicts: list[str] = Field(default_factory=list)
    connected_facts: list[dict[str, str]] = Field(default_factory=list)
    importance_weight: float | None = None
    shortcut_route: str | None = None


class FinderJudge(wire.Closed):
    status: Literal["judged", "unjudged", "not_needed"]
    skip_reason: str | None
    latency_ms: int
    model: str | None
    candidates: int


class FinderRecall(wire.Closed):
    _verify_ms: int = PrivateAttr(default=0)
    _verify_statements: int = PrivateAttr(default=0)
    #: Pages the indexes proposed before verification.
    matched: int
    #: Pages that passed the page-read checks, sent to the judge (at most 15).
    authorized: int
    #: Of those, pages that also passed the library's word-coverage cut; they lead recall order.
    word_ranked: int
    complete: bool
    #: Why recall is incomplete; null when complete.
    stopped: Literal["time_budget", "bounded_read", "no_searchable_words"] | None
    #: Milliseconds spent opening the bound read leg, before the allowance starts.
    leg_ms: int
    latency_ms: int


class BrainFinderResult(wire.Closed):
    question: str
    match: Literal["strong", "weak", "none", "unjudged"]
    entries: list[FinderEntry]
    judge: FinderJudge
    recall: FinderRecall
    guidance: str
    latency_ms: int
    sufficient_to_answer: bool = False
    query_route: str = "fact_lookup"
    broad_summary: dict[str, Any] | None = None


@dataclass(frozen=True)
class _Candidate:
    ranked: Ranked
    head: str
    why: str
    provenance: wire.BrainProvenanceBindingV1 | None = None
    unit: Any = None


def _native_provenance(page: Any) -> wire.BrainProvenanceBindingV1 | None:
    if getattr(page, "authority", None) != "native_brain" or getattr(page, "alias_from", None):
        return None
    revision = getattr(page, "current_revision", None)
    content_hash = wire.NativeCompositionDigestV1(value=page.composition_hash)
    if isinstance(revision, wire.NativeRevision):
        return wire.NativeBrainProvenanceBindingV1(
            page_id=revision.page_id, revision=revision.revision_id,
            version=revision.version, composition_hash=content_hash,
        )
    if isinstance(revision, wire.NativeUnversioned):
        return wire.NativeUnversionedProvenanceBindingV1(
            page_id=revision.page_id, composition_hash=content_hash,
        )
    return None


_POOL: concurrent.futures.ThreadPoolExecutor | None = None
_POOL_LOCK = threading.Lock()


def _pool() -> concurrent.futures.ThreadPoolExecutor:
    """Small module-level pool, never joined per call: a straggler ends on its own timeout."""

    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = concurrent.futures.ThreadPoolExecutor(
                max_workers=FINDER_PARALLEL_REQUESTS, thread_name_prefix="jev-find"
            )
        return _POOL


def _elapsed_ms(started: float) -> int:
    return max(0, round((time.monotonic() - started) * 1000))


def _clip(text: str, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    cut = flat[: limit - 1].rsplit(" ", 1)[0] or flat[: limit - 1]
    return cut + "…"


def _entity_heads(context: KnowledgeRequestContext, verified: list[tuple[Any, Any, Any]]) -> dict[str, str]:
    """The accepted statement of each verified entity page, in one bounded read.

    The catalog entry of an entity page carries only its title, and the judge needs words to
    judge. This is the statement the wiki shows for the verified member revision, read the way the
    catalog's own excerpt read reads it.
    """

    revisions = {
        page.selected_id: candidate.key
        for candidate, page, _entry in verified
        if getattr(candidate, "authority", "") == "entity"
    }
    if not revisions:
        return {}
    heads: dict[str, str] = {}
    for row in (
        identity_rows(context)
        .filter(id__in=list(revisions))
        .order_by("id")
        .annotate(_finder_head=Substr(statement_expression(), 1, FINDER_HEAD_CHARS))
        .values("id", "_finder_head")
    ):
        key = revisions.get(row["id"])
        if key and row["_finder_head"] and key not in heads:
            heads[key] = str(row["_finder_head"])
    return heads


def _native_visible(context: KnowledgeRequestContext, docs: list[LibraryDoc]) -> list[LibraryDoc]:
    """Drop the native pages the reader may not see (D50 clause 4), exactly as the Brain read does."""

    if not any(doc.kind == "native" for doc in docs):
        return docs
    from .brain_reads import _visibility_scope
    from .brain_visibility import page_is_visible

    reader, organization = _visibility_scope(context)
    kept: list[LibraryDoc] = []
    for doc in docs:
        if doc.kind != "native":
            kept.append(doc)
            continue
        if doc.page is None or organization is None:
            continue
        facets = doc.page.facets if isinstance(getattr(doc.page, "facets", None), dict) else {}
        if facets.get("epistemic_status") == "debunked":
            continue
        if page_is_visible(doc.page, reader, organization=organization)[0]:
            kept.append(doc)
    return kept


def _head_for(doc: LibraryDoc, entity_heads: dict[str, str]) -> str:
    if doc.kind == "entity":
        text = entity_heads.get(doc.key) or ""
    elif doc.kind == "native":
        text = plain_wikitext(doc.body) or " ".join(plain_wikitext(claim) for claim in doc.claims)
    else:
        text = ""
    return _clip(text or doc.type_label, FINDER_HEAD_CHARS)


def _recall(
    context: KnowledgeRequestContext,
    question: str,
    *,
    include_native: bool,
    deadline: float | None,
) -> tuple[list[_Candidate], FinderRecall, float]:
    """Authorized, word-ranked candidates for ``question``, and the call's deadline."""

    from .library_candidates import budget_for, collect, verify

    leg_started = time.monotonic()
    context = enable_request_memo(replace(context))
    with read_leg(context):
        started = time.monotonic()
        if deadline is None:
            deadline = started + FINDER_DEADLINE_SECONDS
        recall_deadline = deadline - FINDER_JUDGE_RESERVE_SECONDS
        # Collection stops early enough to leave authorization its own share: both used to run to
        # ``recall_deadline``, so a collection that spent it left ``verify`` nothing (staging: 32
        # pages matched, 0 authorized).
        # A caller's shorter deadline splits its recall window in the same proportion, so a
        # small window still collects and still authorizes.
        share = FINDER_VERIFY_RESERVE_SECONDS / (FINDER_DEADLINE_SECONDS - FINDER_JUDGE_RESERVE_SECONDS)
        collect_deadline = recall_deadline - min(
            FINDER_VERIFY_RESERVE_SECONDS, max(0.0, recall_deadline - started) * share
        )
        # ``include_source_backed=False`` is the library box's population: a source-backed native
        # page is represented by its canonical entity, which the /wiki mount can serve.
        selected = collect(context, question, include_source_backed=False, deadline=collect_deadline)
        collect_timed_out = time.monotonic() >= collect_deadline
        # A run that may not see native pages does not spend verification slots on them.
        proposed = (
            selected.candidates
            if include_native
            else [candidate for candidate in selected.candidates if candidate.authority != "native"]
        )
        verify_statements = 0

        def count_verify(execute, sql, params, many, execution_context):
            nonlocal verify_statements
            verify_statements += 1
            return execute(sql, params, many, execution_context)

        verify_started = time.monotonic()
        with connections[current_tenant_db_alias()].execute_wrapper(count_verify):
            outcome = verify(
                context,
                proposed,
                budget=budget_for(started),
                opening=None,
                limit=FINDER_MAX_CANDIDATES,
                deadline=recall_deadline,
                max_pages=FINDER_MAX_CANDIDATES,
                reserve_ms=FINDER_DOCS_RESERVE_MS,
            )
        verify_ms = _elapsed_ms(verify_started)
        provenance = {
            candidate.key: _native_provenance(page)
            for candidate, page, _entry in outcome.verified
        }
        docs = _docs_from_verified(context, outcome.verified, include_source_backed=False)
        entity_heads = _entity_heads(context, outcome.verified)
        from .brain_knowledge_units import (
            collect_connected_facts_for_pages,
            collect_inline_conflicts_for_pages,
            compile_page_knowledge_units,
            select_best_unit_for_question,
        )

        verified_native_pages = [
            doc.page
            for doc in docs
            if doc.kind == "native" and getattr(doc, "page", None) is not None
        ]
        conflicts_by_slug = (
            collect_inline_conflicts_for_pages(context, verified_native_pages)
            if verified_native_pages and outcome.complete and not collect_timed_out
            else {}
        )
        connected_by_slug = (
            collect_connected_facts_for_pages(context, verified_native_pages)
            if verified_native_pages and outcome.complete and not collect_timed_out
            else {}
        )
    if not include_native:
        docs = [doc for doc in docs if doc.kind != "native"]
    docs = _native_visible(context, docs)
    for doc in docs:
        if doc.kind == "entity" and not doc.body:
            # The statement is the entity's words; the ranker reads it as body text.
            doc.body = entity_heads.get(doc.key, "")
    word_ranked = rank_library(docs, question).ranked
    # The library box drops a page that covers too few of a long question's words; that cut is
    # right for a search box. Here the judge is the precision step, so every authorized page the
    # indexes proposed stays a candidate: the word-ranked pages first, then the rest in
    # verification order. No page is scored by a second ranker.
    kept = {id(item.doc) for item in word_ranked}
    ranked = [
        *word_ranked,
        *(
            Ranked(doc=doc, score=0.0, quality="related", matched_fields=[], matched_stems=set())
            for doc in docs
            if id(doc) not in kept
        ),
    ][:FINDER_MAX_CANDIDATES]

    candidates: list[_Candidate] = []
    for item in ranked:
        head = _head_for(item.doc, entity_heads)
        snippet, _highlights = snippet_for(item)
        best_unit = None
        if item.doc.kind == "native" and getattr(item.doc, "page", None) is not None:
            pg = item.doc.page
            units = compile_page_knowledge_units(
                pg,
                claims=item.doc.claims,
                connected_facts=connected_by_slug.get(pg.slug, ()),
                conflicts=conflicts_by_slug.get(pg.slug, ()),
                question_hint=question,
            )
            best_unit = select_best_unit_for_question(units, question)
        candidates.append(
            _Candidate(
                ranked=item,
                head=head,
                why=_clip(snippet or head, FINDER_WHY_CHARS),
                provenance=provenance.get(item.doc.key),
                unit=best_unit,
            )
        )
    complete = bool(selected.complete and outcome.complete)
    stopped: Literal["time_budget", "bounded_read", "no_searchable_words"] | None = None
    if not selected.probed:
        stopped = "no_searchable_words"
    elif not complete:
        # A collection cut at its own deadline is a spent time budget too, even when
        # authorization then finished before ``recall_deadline``.
        timed_out = (collect_timed_out and not selected.complete) or (
            time.monotonic() >= recall_deadline
        )
        stopped = "time_budget" if timed_out else "bounded_read"
        logger.warning(
            "brain finder recall degraded organization=%s request=%s stopped=%s unread=%d",
            context.organization_id,
            context.request_id,
            stopped,
            outcome.unread,
        )
    recall = FinderRecall(
        matched=selected.matched,
        authorized=len(candidates),
        word_ranked=min(len(word_ranked), len(candidates)),
        complete=complete,
        stopped=stopped,
        leg_ms=max(0, round((started - leg_started) * 1000)),
        latency_ms=_elapsed_ms(started),
    )
    recall._verify_ms = verify_ms
    recall._verify_statements = verify_statements
    return candidates, recall, deadline


def _questions(ids: list[str]) -> dict[str, NoulQuestion | ChoiceQuestion]:
    questions: dict[str, NoulQuestion | ChoiceQuestion] = {
        cid: NoulQuestion(
            instructions=(
                f'Does the page "{cid}" in the state directly answer or cover what the '
                "question in the state is asking about? Count acronyms, abbreviations, and "
                "equivalent business phrasing as matches (for example, ICP for ideal customer "
                "profile). Answer no when a page only shares a generic word such as company, "
                "brain, or customer without answering the question."
            ),
            criteria={
                "yes": (
                    "The page defines, explains, or provides facts that directly help answer "
                    "the question, including via equivalent acronyms or business phrasing."
                ),
                "no": (
                    "The page is about a different subject or only overlaps on generic words "
                    "(such as company, brain, knowledge, or customer)."
                ),
            },
        )
        for cid in ids
    }
    if len(ids) >= 2:
        # Ids only: tenant text stays in the state, never in a question field.
        questions["best"] = ChoiceQuestion(
            instructions=(
                "Which page in the state best answers the question in the state, including "
                "equivalent acronyms or business phrasing?"
            ),
            criteria={cid: None for cid in ids},
        )
    return questions


@dataclass(frozen=True)
class _Judged:
    status: Literal["judged", "unjudged", "not_needed"]
    skip_reason: str | None
    latency_ms: int
    scores: dict[str, float]
    best: dict[str, float]


def _judge(
    *,
    organization_id: str,
    question: str,
    candidates: list[_Candidate],
    client: JudgmentClient,
    deadline: float,
) -> _Judged:
    started = time.monotonic()
    if not candidates:
        return _Judged("not_needed", "no_candidates", 0, {}, {})
    if deadline - started < FINDER_MIN_JUDGE_SECONDS:
        return _Judged("unjudged", SKIP_TIMEOUT, 0, {}, {})
    ids = [f"c{index}" for index in range(len(candidates))]
    state = {
        "job": FINDER_JOB,
        "question": question,
        "candidates": [
            {
                "id": cid,
                "kind": candidate.ranked.doc.kind,
                "title": _clip(plain_wikitext(candidate.ranked.doc.title), 160),
                "head": candidate.head,
            }
            for cid, candidate in zip(ids, candidates)
        ],
    }
    future = _pool().submit(  # FAULT-3: the stage scope rides into the pool thread
        paid_call_scope.carry(client.decide_with_status),
        organization_id=organization_id,
        state=state,
        questions=_questions(ids),
        deadline=deadline,
    )
    done, _pending = concurrent.futures.wait([future], timeout=max(0.0, deadline - time.monotonic()))
    if not done:
        # The straggler is abandoned, never cancelled; its thread ends on its own httpx timeout.
        return _Judged("unjudged", SKIP_TIMEOUT, _elapsed_ms(started), {}, {})
    try:
        decision = future.result()
    except Exception:
        logger.warning("brain finder judge raised; returning recall order", exc_info=True)
        return _Judged("unjudged", SKIP_BAD_RESPONSE, _elapsed_ms(started), {}, {})
    if not decision.ok or decision.response is None:
        return _Judged("unjudged", decision.skip_reason or decision.status, _elapsed_ms(started), {}, {})
    answers = decision.response.answers
    scores: dict[str, float] = {}
    for cid in ids:
        answer = answers.get(cid)
        if not isinstance(answer, NoulAnswer):
            return _Judged("unjudged", SKIP_BAD_RESPONSE, _elapsed_ms(started), {}, {})
        scores[cid] = round(min(1.0, max(0.0, float(answer.noul))), 3)
    best: dict[str, float] = {}
    choice = answers.get("best")
    if len(ids) >= 2:
        if not isinstance(choice, ChoiceAnswer):
            return _Judged("unjudged", SKIP_BAD_RESPONSE, _elapsed_ms(started), {}, {})
        best = {
            cid: round(min(1.0, max(0.0, float(choice.probabilities.get(cid, 0.0)))), 3)
            for cid in ids
        }
    return _Judged("judged", None, _elapsed_ms(started), scores, best)


def _pages(count: int) -> str:
    return "page" if count == 1 else "pages"


def _entry(candidate: _Candidate, score: float | None) -> FinderEntry:
    doc = candidate.ranked.doc
    wiki_kind = _WIKI_KIND.get(doc.kind)
    page_slug: str | None = None
    if doc.kind == "native":
        page_obj = getattr(doc, "page", None)
        page_slug = str(getattr(page_obj, "slug", "") or "").strip() or None
        key_str = str(doc.key or "")
        is_mountable_native = page_obj is None or (
            str(getattr(page_obj, "visibility", "") or "") == "org"
            and getattr(page_obj, "source_projection_id", None) is None
            and str(getattr(page_obj, "page_type", "") or "") not in {"index", "outcome", "debunked"}
        )
        if not (is_mountable_native and key_str.startswith("brain:")):
            wiki_kind = None
    unit = getattr(candidate, "unit", None)
    entry = FinderEntry(
        path=path_for_subject(wiki_kind, doc.key) if wiki_kind else None,
        subject_key=doc.key,
        title=_clip(plain_wikitext(doc.title), 160) or "Untitled",
        kind=doc.kind,
        score=score,
        # A page outside the mount cannot be opened, so its whole head is what the agent reads.
        why_snippet=candidate.why if wiki_kind else candidate.head,
        provenance=candidate.provenance,
        canonical_question=unit.canonical_question if unit is not None else None,
        distilled_answer=unit.distilled_answer if unit is not None else None,
        epistemic_status=unit.epistemic_status if unit is not None else None,
        agent_rule=unit.agent_rule if unit is not None else None,
        purpose=unit.purpose if unit is not None else None,
        state_key=unit.state_key if unit is not None else None,
        conflicts=list(unit.conflicts) if unit is not None else [],
        connected_facts=list(unit.connected_facts) if unit is not None else [],
        importance_weight=unit.importance_weight if unit is not None else None,
        shortcut_route=unit.shortcut_route if unit is not None else None,
    )
    entry._slug = page_slug
    return entry


def _native_page_candidates(
    context: KnowledgeRequestContext,
    question: str,
    pages: list[Any],
) -> list[_Candidate]:
    from .brain_knowledge_units import (
        collect_connected_facts_for_pages,
        collect_inline_conflicts_for_pages,
        compile_page_knowledge_units,
        select_best_unit_for_question,
    )

    if not pages:
        return []
    conflicts_by_slug = collect_inline_conflicts_for_pages(context, pages)
    connected_by_slug = collect_connected_facts_for_pages(context, pages)
    out: list[_Candidate] = []
    for pg in pages:
        units = compile_page_knowledge_units(
            pg,
            connected_facts=connected_by_slug.get(pg.slug, ()),
            conflicts=conflicts_by_slug.get(pg.slug, ()),
            question_hint=question,
        )
        best_unit = select_best_unit_for_question(units, question)
        doc = LibraryDoc(
            key=f"brain:{pg.id}",
            kind="native",
            title=pg.title,
            type_label=pg.page_type,
            body=pg.body,
            claims=(),
            page=pg,
        )
        ranked = Ranked(
            doc=doc,
            score=0.0,
            quality="related",
            matched_fields=[],
            matched_stems=set(),
        )
        head = _clip(
            f"{best_unit.canonical_question} {best_unit.distilled_answer}",
            FINDER_HEAD_CHARS,
        )
        out.append(
            _Candidate(
                ranked=ranked,
                head=head,
                why=_clip(best_unit.distilled_answer, FINDER_WHY_CHARS),
                provenance=None,
                unit=best_unit,
            )
        )
    return out


def _semantic_fallback_candidates(
    context: KnowledgeRequestContext,
    question: str,
) -> list[_Candidate]:
    """Two-tier Jev semantic recall when lexical collect() finds 0 candidates (zero vector DB)."""

    from .brain_knowledge_units import _visible_accepted_native_pages

    pages = _visible_accepted_native_pages(context)[:FINDER_MAX_CANDIDATES]
    return _native_page_candidates(context, question, pages)


def _merge_always_on_native_candidates(
    context: KnowledgeRequestContext,
    question: str,
    existing: list[_Candidate],
) -> list[_Candidate]:
    """Ensure authorized always-on Core Pack pages are visible to Jev alongside lexical recall."""

    from .brain_knowledge_units import _visible_accepted_native_pages

    existing_keys = {str(cand.ranked.doc.key or "") for cand in existing}
    always_on_pages = [
        pg
        for pg in _visible_accepted_native_pages(context, always_on_only=True)
        if f"brain:{pg.id}" not in existing_keys
    ]
    if not always_on_pages:
        return existing
    core_extras = _native_page_candidates(context, question, always_on_pages)
    if len(existing) + len(core_extras) <= FINDER_MAX_CANDIDATES:
        return [*existing, *core_extras]
    # Keep at least half the judge window for top lexical hits while fitting Core Pack pages.
    core_cap = min(len(core_extras), max(1, FINDER_MAX_CANDIDATES // 2))
    lexical_cap = FINDER_MAX_CANDIDATES - core_cap
    return [*existing[:lexical_cap], *core_extras[:core_cap]]


def _current_native_candidates(context, candidates: list[_Candidate]) -> list[_Candidate]:
    """For an assistant ranking, use the authorized current claim excerpts for native pages."""
    from .current_evidence import current_claims, readable_pages

    slugs = list(dict.fromkeys(
        item.ranked.doc.page.slug for item in candidates
        if item.ranked.doc.kind == "native" and item.ranked.doc.page is not None
    ))
    if not slugs:
        return [item for item in candidates if item.ranked.doc.kind != "native"]
    rows = readable_pages(context, slugs)
    by_id = {str(row["id"]): row for row in rows}
    result = []
    for item in candidates:
        doc = item.ranked.doc
        if doc.kind != "native":
            result.append(item)
            continue
        row = by_id.get(str(getattr(doc.page, "id", "")))
        if row is None:
            continue
        text = " ".join(claim.text for claim in current_claims(row))
        result.append(replace(item, head=_clip(text, FINDER_HEAD_CHARS),
                              why=_clip(text, FINDER_WHY_CHARS)))
    return result


def find_in_brain(
    context: KnowledgeRequestContext,
    *,
    question: str,
    include_native: bool = True,
    client: JudgmentClient | None = None,
    deadline: float | None = None,
    semantic_fallback: bool = False,
    current_evidence: bool = False,
) -> BrainFinderResult:
    """Name the Brain pages worth reading for ``question``, judged by Jev, in one bounded step."""

    from .brain_knowledge_units import (
        DEFAULT_IMPORTANCE_WEIGHT,
        build_broad_catalog_summary,
        classify_query_route,
        extract_temporal_window,
        importance_multiplier,
    )

    needle = " ".join(str(question or "").split())
    if not needle:
        raise KnowledgeServiceError("question must contain a non-whitespace value")
    if len(needle) > MAX_QUERY_CHARS:
        raise KnowledgeServiceError(f"question exceeds the {MAX_QUERY_CHARS}-character limit")
    _validate_context(context, write=False)
    started = time.monotonic()
    query_route = classify_query_route(context, needle)
    broad_summary = (
        build_broad_catalog_summary(context)
        if include_native and query_route == "broad_aggregation"
        else None
    )
    temporal_window = extract_temporal_window(needle) if query_route == "temporal_window" else None

    candidates, recall, deadline = _recall(
        context, needle, include_native=include_native, deadline=deadline
    )
    if not candidates and semantic_fallback and include_native:
        candidates = _semantic_fallback_candidates(context, needle)
        if candidates:
            recall = recall.model_copy(update={
                "matched": max(recall.matched, len(candidates)),
                "authorized": len(candidates),
                "word_ranked": 0,
            })
    elif include_native and candidates:
        merged = _merge_always_on_native_candidates(context, needle, candidates)
        if len(merged) != len(candidates) or any(a is not b for a, b in zip(merged, candidates)):
            candidates = merged
            updated_recall = recall.model_copy(
                update={"authorized": max(recall.authorized, len(candidates))}
            )
            updated_recall._verify_ms = recall._verify_ms
            updated_recall._verify_statements = recall._verify_statements
            recall = updated_recall

    if current_evidence:
        candidates = _current_native_candidates(context, candidates)

    judged = _judge(
        organization_id=str(context.organization_id),
        question=needle,
        candidates=candidates,
        client=client or CLIENT,
        deadline=deadline,
    )
    ids = [f"c{index}" for index in range(len(candidates))]
    timed_out = recall.stopped == "time_budget"
    said_timed_out = False
    if judged.status == "judged":
        def _rank_key(index: int) -> tuple[float, int]:
            base_score = (
                judged.scores[ids[index]] * (1 - FINDER_CHOICE_WEIGHT)
                + judged.best.get(ids[index], judged.scores[ids[index]]) * FINDER_CHOICE_WEIGHT
            )
            cand = candidates[index]
            unit = cand.unit
            if unit is not None and unit.importance_weight != DEFAULT_IMPORTANCE_WEIGHT:
                base_score *= importance_multiplier(unit.importance_weight)
            if temporal_window is not None and getattr(cand.ranked.doc, "page", None) is not None:
                pg = cand.ranked.doc.page
                pg_date = pg.last_verified or (pg.as_of.date() if getattr(pg, "as_of", None) else None)
                if pg_date is not None and temporal_window[0] <= pg_date <= temporal_window[1]:
                    base_score *= 1.35
            return (-base_score, index)

        order = sorted(range(len(candidates)), key=_rank_key)
        entries = [
            _entry(candidates[index], judged.scores[ids[index]])
            for index in order[:FINDER_MAX_ENTRIES]
        ]
        top = max(judged.scores.values())
        match: Literal["strong", "weak", "none", "unjudged"] = (
            "strong" if top >= FINDER_WEAK_MATCH_SCORE else "weak"
        )
        if match == "strong":
            guidance = GUIDANCE_JUDGED
        elif timed_out:
            guidance = GUIDANCE_WEAK_TIMED_OUT.format(
                confirmed=recall.authorized, matched=recall.matched, pages=_pages(recall.matched)
            )
            said_timed_out = True
        else:
            guidance = GUIDANCE_WEAK
    elif judged.status == "not_needed":
        entries = []
        match = "none" if recall.complete else "unjudged"
        if recall.stopped == "no_searchable_words":
            guidance = GUIDANCE_NO_WORDS
        elif timed_out:
            guidance = GUIDANCE_TIMED_OUT.format(
                matched=recall.matched, pages=_pages(recall.matched)
            )
            said_timed_out = True
        elif not recall.complete:
            guidance = GUIDANCE_INCOMPLETE_EMPTY
        else:
            guidance = GUIDANCE_EMPTY
    else:
        entries = [_entry(candidate, None) for candidate in candidates[:FINDER_MAX_ENTRIES]]
        match = "unjudged"
        guidance = GUIDANCE_UNJUDGED.format(reason=judged.skip_reason)
    if any(entry.path is None for entry in entries):
        guidance += GUIDANCE_PATHLESS
    if recall.stopped in _STOPPED_REASON and not said_timed_out:
        guidance += GUIDANCE_INCOMPLETE.format(reason=_STOPPED_REASON[recall.stopped])
    sufficient = bool(
        (match == "strong" and any(e.distilled_answer for e in entries))
        or (broad_summary is not None and broad_summary.get("total_accepted_pages", 0) > 0)
    )
    return BrainFinderResult(
        question=needle,
        match=match,
        entries=entries,
        judge=FinderJudge(
            status=judged.status,
            skip_reason=judged.skip_reason,
            latency_ms=judged.latency_ms,
            model=JEV_MODEL_PIN if judged.status == "judged" else None,
            candidates=len(candidates),
        ),
        recall=recall,
        guidance=guidance,
        latency_ms=_elapsed_ms(started),
        sufficient_to_answer=sufficient,
        query_route=query_route,
        broad_summary=broad_summary,
    )


__all__ = [
    "FINDER_DEADLINE_SECONDS",
    "FINDER_MAX_CANDIDATES",
    "FINDER_MAX_ENTRIES",
    "FINDER_WEAK_MATCH_SCORE",
    "BrainFinderResult",
    "FinderEntry",
    "FinderJudge",
    "FinderRecall",
    "find_in_brain",
]
