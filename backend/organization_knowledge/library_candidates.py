"""Where a library question starts: indexes propose pages, verification proves them.

The library search used to answer from one whole-population verified read. That read is
correct but it cannot answer at library scale: every catalog page is verified before the first
result is ranked, so at a few hundred pages its request budget is already spent
(``MetadataReadExceeded``, HTTP 503) and a question never reaches an answer. This module
replaces that read with two bounded stages.

**Candidates from indexes.** For each authority the question is probed against lowered text an
index already covers: a Brain page's title, body, aliases, roles and owner, its accepted claims,
an accepted projection's stored ``search_document``, an article's payload title, a Playbook's
title; a word that names a page type is matched by equality on the page-type index instead. A
probe is a lowercase ``LIKE`` over the question's words and their stems plus a ``pg_trgm``
word-similarity probe (``%>``), which is what finds a misspelling or a differently inflected
word: ``supresion`` reaches ``suppress`` and ``suppression``, ``akme`` reaches ``Acme``,
``compani`` reaches ``company``. The similarity arm runs on the short fields (title, aliases,
roles, owner, claims) only; a page body is probed by substring, because one common trigram
makes the trigram index return most of a library's bodies for no match. Every probe returns at
most ``PROBE_ROWS`` rows, holds no ``ORDER BY`` (a cap over a sorted set would sort every match
before it could stop) and is restricted to a bitmap index path, so a rare term stops at its
first matches and an ordinary term costs the index's own work rather than the library's rows
(measured 82 ms for a term matching most of a 105K-page library).

**Authority from verification.** Only the best ``CANDIDATES_PER_SOURCE`` pages per authority
are kept, and each is verified through the catalog's own machinery (:func:`verify_page`,
:func:`verified_entry`): grants, retraction, current membership, retention, freshness and
source authorization are decided there, exactly as they are for a page read. A page that fails
verification contributes no title, snippet or count.

The reply's bounds are stated rather than implied: ``complete`` is false when a probe reached
its row cap, when a selected page was never verified, when one page's verification hit its own
freshness expiry, or when the question had no probe-able term at all. Cost is the probes plus
the verified pages; nothing here walks the population. The reasoned decision is recorded in
``docs/contracts/organization-knowledge/company-brain-catalog.v1.md``.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Iterable, Iterator, Literal

from django.contrib.postgres.lookups import TrigramWordSimilar
from django.core.cache import cache
from django.db import OperationalError, connections, transaction
from django.db.models import CharField, F, Q, TextField, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce, Lower
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias

from . import wiki_catalog_contracts as wire
from ._wiki_catalog_documents import Root, document_rows, native_library
from ._wiki_catalog_sources import (
    Budget,
    ClaimMeta,
    claim_metadata_rows,
    CatalogChanged,
    Selector,
    VerificationProgress,
    article_rows,
    begin_operation_proofs,
    fingerprint,
    live_sources,
    enable_request_memo,
    operation_proofs,
    scoped,
)
from ._wiki_catalog_windows import verify_page
from .brain_ontology import ROLE_VOCABULARY
from .brain_reads import _accepted_pages, _source_views
from .graph_snapshot import _eligible_projections
from .library_search import (
    _implied_triggers,
    _query_terms,
    edit_distance,
    plain_wikitext,
    stem,
    tokens,
    typo_allowance,
)
from .models import (
    AcceptedKnowledgeIdentityKey,
    AcceptedKnowledgeProjection,
    BrainClaim,
    BrainPage,
    Playbook,
)
from .object_types import load_organization_labels
from .services import KnowledgeNotFound, KnowledgeRequestContext
from .wiki_articles import ARTICLE_OBJECT_TYPE, ARTICLE_PROVIDER_KEY
from .wiki_catalog import verified_entry

# Django registers the pg_trgm operator lookups only when ``django.contrib.postgres`` is
# installed, and this tree uses the extension without installing the app. Register the one
# lookup the probes need on the field types they compare.
CharField.register_lookup(TrigramWordSimilar)
TextField.register_lookup(TrigramWordSimilar)

logger = logging.getLogger(__name__)

#: Count of search legs/pages this process degraded to an incomplete answer, for alerting.
SEARCH_LEG_DEGRADED = 0
#: Count of searches whose coverage populations could not be counted inside their bounded attempt.
COVERAGE_UNKNOWN = 0


def _coverage_unknown(context: KnowledgeRequestContext, fingerprint: str | None) -> None:
    """Record one bounded coverage attempt the database cancelled.

    A cold cache is a normal state, not degradation, so this is an information event with its own
    counter rather than ``_degraded``: that one increments ``SEARCH_LEG_DEGRADED``, the number an
    operator reads to see probes and pages being cancelled mid-read.
    """

    global COVERAGE_UNKNOWN
    COVERAGE_UNKNOWN += 1
    logger.info(
        "coverage unknown organization=%s request=%s fingerprint=%s",
        getattr(context, "organization_id", ""),
        getattr(context, "request_id", ""),
        fingerprint or "",
    )


def _degraded(context: KnowledgeRequestContext, leg: str, exc: BaseException, started: float, deadline: float | None) -> None:
    """Record one degraded leg with the fixed field set an operator needs."""

    global SEARCH_LEG_DEGRADED
    SEARCH_LEG_DEGRADED += 1
    logger.warning(
        "library search leg degraded organization=%s request=%s leg=%s sqlstate=%s error=%s "
        "elapsed_ms=%d remaining_ms=%s",
        getattr(context, "organization_id", ""),
        getattr(context, "request_id", ""),
        leg,
        getattr(getattr(exc, "__cause__", None), "sqlstate", ""),
        type(exc).__name__,
        int((time.monotonic() - started) * 1000),
        _remaining_ms(deadline, 0) if deadline is not None else "",
    )

#: Rows one probe may return. No probe sorts its matches, so this is also the row work bound.
PROBE_ROWS = 300
#: Pages kept per authority for verification, from the measured per-page verification cost.
CANDIDATES_PER_SOURCE = 40
#: Wall-clock allowance for one search read, in seconds, measured from the request's start.
SEARCH_REQUEST_SECONDS = 2.4
#: The answer phase always keeps this much of the allowance for its own reads.
DOCS_RESERVE_MS = 500
#: One probe statement may not hold the read longer than this.
CANDIDATE_STATEMENT_MS = 500
#: One verified page may not hold the read longer than this (per page, not per statement).
VERIFY_PAGE_MS = 400
#: The budget of one whole coverage attempt, in milliseconds — not a per-statement timeout. It is
#: re-armed from the attempt's remaining time before each population count, so the counts share one
#: bound instead of each getting its own window (five counts under one statement bound would total
#: five times this). The measured cold count on the real organization is 6,008 ms, so this budget is
#: expected to be spent and the attempt cancelled: that is answered as an unknown population, never
#: as a 503, and each cancelled attempt leaves the pages warm for the next read.
COVERAGE_REQUEST_MS = 1_500
#: A search verifies at most this many pages (the caller's limit can lower it).
VERIFY_MAX_PAGES = 3
#: At least one candidate per authority is chosen before the global score fill (best effort).
VERIFY_FLOOR_PER_AUTHORITY = 1
#: Coverage and identity-key completion are cached for this long.
COVERAGE_TTL_SECONDS = 300
#: The trigram word-similarity floor for candidate probes. The default 0.6 refuses a
#: transposition ("supresion" against "suppression" is 0.571). Candidates are over-inclusive by
#: design; the ranker applies the strict spelling rule afterwards.
WORD_SIMILARITY_THRESHOLD = 0.4
#: A trigram probe needs at least this many characters to select anything from the index.
PROBE_MIN_CHARS = 3
#: SQLSTATE for a statement the database cancelled (``statement_timeout``).
QUERY_CANCELED = "57014"

#: Page-type values named by a word, from the closed page-type vocabulary. A word may name
#: several kinds ("company" is both a page type and part of "Company Description"); every one of
#: them is probed, because the probe only has to be over-inclusive.
_TYPE_PROBES: dict[str, tuple[str, ...]] = {}
for _value, _label in BrainPage.PageType.choices:
    for _word in tokens(str(_label)):
        _found = list(_TYPE_PROBES.get(stem(_word), ()))
        if _value not in _found:
            _found.append(_value)
        _TYPE_PROBES[stem(_word)] = tuple(_found)

#: Role names keyed by their stem, so "customers" and "customer" both probe ``customer``.
_ROLE_PROBES: dict[str, str] = {stem(_role): _role for _role in ROLE_VOCABULARY}


class SearchUnavailable(RuntimeError):
    """The search read cannot answer at all; the transport maps this to the catalog's 503."""


class CandidateProbeExceeded(RuntimeError):
    """A candidate probe ran past its statement bound; the read answers with what it has."""


@dataclass(frozen=True)
class Probe:
    """The words one question contributes to the index probes."""

    #: Substring probes: the typed words and their stems, lowercased, at least 3 characters.
    variants: tuple[str, ...]
    #: Word-similarity probes: the typed words, at least 3 characters.
    similar: tuple[str, ...]
    #: Brain page types the question names ("buying signal" -> buying-signal).
    kinds: tuple[str, ...]
    #: Role words the question names ("competitors" -> competitor).
    roles: tuple[str, ...]

    @property
    def usable(self) -> bool:
        return bool(self.variants or self.similar or self.kinds or self.roles)


def probe_for(query: str) -> Probe:
    """The probe words for a question: its content words, their stems and its related words.

    ``_query_terms`` and ``_implied_triggers`` are the ranker's own reading of a question, so a
    probe starts from the same words the answer will later be ranked on. The library's related
    words are probed too ("never contact" -> "suppress"), or a page that files the idea under a
    different word would never become a candidate.
    """

    terms = _query_terms(query)
    related: list[str] = []
    for _phrase, words in _implied_triggers(" ".join(tokens(query))):
        related.extend(words)
    variants: list[str] = []
    similar: list[str] = []
    kinds: list[str] = []
    roles: list[str] = []
    for source in (*terms, *related):
        for word in tokens(source):
            for form in (word, stem(word)):
                if len(form) >= PROBE_MIN_CHARS and form not in variants:
                    variants.append(form)
            if len(word) >= PROBE_MIN_CHARS and word not in similar:
                similar.append(word)
            for kind in _TYPE_PROBES.get(stem(word), ()):
                if kind not in kinds:
                    kinds.append(kind)
            role = _ROLE_PROBES.get(stem(word))
            if role is not None and role not in roles:
                roles.append(role)
    return Probe(
        variants=tuple(variants),
        similar=tuple(similar),
        kinds=tuple(kinds),
        roles=tuple(roles),
    )


@dataclass(frozen=True)
class Candidate:
    """One page an index proposed, before verification decides whether a caller may have it."""

    key: str
    authority: Literal["native", "entity", "article", "playbook", "motion_brief"]
    score: float
    page_id: uuid.UUID | None = None
    #: The question named this page's own kind (``BrainPage.page_type``): the typed constraint that
    #: reserves a verification slot, because a kind signal scores below any word the page holds.
    kind: bool = False


@dataclass
class CandidateSet:
    candidates: list[Candidate]
    #: True when a probe reached its row cap, so the candidate set is not exhaustive.
    truncated: bool
    #: False when the question contributed no probe-able word.
    probed: bool
    #: Pages the indexes proposed, before verification (a lower bound when a probe capped).
    matched: int = 0

    @property
    def complete(self) -> bool:
        return self.probed and not self.truncated


@dataclass
class Verification:
    #: (candidate, verified page, its wire entry) — the page carries ``alias_from``, which
    #: decides whether a source-backed native page is shown as itself or as its entity.
    verified: list[tuple[Candidate, object, wire.CatalogEntry]] = field(default_factory=list)
    #: Selected pages verification never returned a verdict for: the budget ran out, a page was
    #: deferred, its own freshness expired, or its statement was cancelled.
    unread: int = 0
    #: True when every selected page was verified exactly as selected.
    complete: bool = True


# --- The probe leg ---------------------------------------------------------------------


_PROBE_SETTINGS = (
    "pg_trgm.word_similarity_threshold",
    "enable_seqscan",
    "enable_indexscan",
    "statement_timeout",
)


def _capture_settings(alias: str) -> list[str]:
    """The connection's settings before a probe leg; ``missing_ok`` for pg_trgm's own GUC.

    The extension registers ``pg_trgm.word_similarity_threshold`` only once it has been loaded on
    the connection, and reading it before that raises. Its documented default (0.6) is what an
    unloaded connection behaves with, so that is what a restore of an unset value writes back.
    """

    with connections[alias].cursor() as cursor:
        cursor.execute(
            "SELECT " + ", ".join(f"current_setting('{name}', true)" for name in _PROBE_SETTINGS)
        )
        previous = list(cursor.fetchone())
    if not previous[0]:
        # Unregistered (None) or reset to the empty string: the extension's documented default.
        previous[0] = "0.6"
    return previous


def _apply_settings(alias: str, previous: list[str], *, timeout_ms: int) -> None:
    """Set the probe planner settings for the current transaction, clamped to at least 1 ms.

    Postgres reads ``statement_timeout = 0`` as "no timeout", the opposite of the intent; the
    clamp keeps a spent deadline from disabling the bound.
    """

    with connections[alias].cursor() as cursor:
        cursor.execute(
            "SELECT set_config('pg_trgm.word_similarity_threshold', %s, true), "
            "set_config('enable_seqscan', 'off', true), "
            "set_config('enable_indexscan', 'off', true), "
            "set_config('statement_timeout', %s, true)",
            [str(WORD_SIMILARITY_THRESHOLD), str(max(1, timeout_ms))],
        )


def _restore_settings(alias: str, previous: list[str]) -> None:
    with connections[alias].cursor() as cursor:
        cursor.execute(
            "SELECT set_config('pg_trgm.word_similarity_threshold', %s, true), "
            "set_config('enable_seqscan', %s, true), "
            "set_config('enable_indexscan', %s, true), "
            "set_config('statement_timeout', %s, true)",
            previous,
        )


def _release_bounded_savepoint(
    alias: str,
    savepoint: str,
    previous: list[str],
    context: KnowledgeRequestContext,
    leg: str,
    started: float,
    deadline: float | None,
) -> bool:
    """Restore and release a bounded read, rolling back once on cancellation."""
    try:
        _restore_settings(alias, previous)
        connections[alias].savepoint_commit(savepoint)
    except OperationalError as exc:
        if not _cancelled(exc):
            raise
        connections[alias].savepoint_rollback(savepoint)
        connections[alias].savepoint_commit(savepoint)
        _degraded(context, leg, exc, started, deadline)
        return False
    return True


def _remaining_ms(deadline: float | None, cap: int) -> int:
    if deadline is None:
        return cap
    return max(1, min(cap, int((deadline - time.monotonic()) * 1000)))


def _expired(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _cancelled(exc: OperationalError) -> bool:
    """True only for a statement the database cancelled, never for another operator error."""

    return getattr(exc.__cause__, "sqlstate", None) == QUERY_CANCELED


def _probe(rows, probe: Probe) -> tuple[list[dict], bool]:
    """One capped probe over an annotated queryset whose text column is ``_probe``.

    Substring variants and word-similarity terms are OR-ed into one statement per source, so a
    probe costs one statement. ``order_by()`` clears the model's default ordering: a cap on a
    sorted set would sort every match before it could stop.
    """

    conditions = Q()
    for variant in probe.variants:
        conditions |= Q(**{"_probe__contains": variant})
    for value in probe.similar:
        conditions |= Q(**{"_probe__trigram_word_similar": value})
    if not conditions:
        return [], False
    try:
        rows = list(rows.filter(conditions).order_by()[: PROBE_ROWS + 1])
    except OperationalError as exc:
        if _cancelled(exc):
            raise CandidateProbeExceeded("A library index probe ran past its bound") from exc
        raise
    return (rows[:PROBE_ROWS], len(rows) > PROBE_ROWS)


def _text_score(text: str, probe: Probe) -> float:
    """How many probe words this text holds, counting a stem, prefix, or typo match as a hit."""

    lowered = plain_wikitext(str(text or "")).casefold()
    found = {stem(word) for word in tokens(lowered)}
    if not found:
        return 0.0
    score = 0.0
    matched_found: set[str] = set()
    for term in probe.variants:
        if term in found:
            score += 1.0
            matched_found.add(term)
        elif len(term) >= 4 and any(
            word.startswith(term) and len(word) - len(term) <= 6 for word in found
        ):
            score += 0.85
            for word in found:
                if word.startswith(term) and len(word) - len(term) <= 6:
                    matched_found.add(word)
        elif len(found) <= 6:
            limit = typo_allowance(term)
            if limit:
                for word in found:
                    if abs(len(word) - len(term)) <= limit and edit_distance(term, word, limit) <= limit:
                        score += 0.7
                        matched_found.add(word)
                        break
    if score > 0.0 and len(found) <= 3:
        if found <= matched_found and not (len(found) == 1 and next(iter(found)) in _TYPE_PROBES):
            score += 0.6
    return score


def _rank(candidates: list[Candidate]) -> tuple[list[Candidate], bool]:
    """The best candidates, deterministically ordered, never more than the per-source bound.

    The second element says the bound cut this source's candidates, which the answer reports as
    an incomplete read rather than as an exhaustive one.
    """

    unique: dict[str, Candidate] = {}
    for candidate in candidates:
        kept = unique.get(candidate.key)
        if kept is None:
            unique[candidate.key] = candidate
            continue
        # Keep the better score and the kind flag: a page reached twice is still of the kind the
        # question named, and dropping the flag here would silently lose the reserved slot.
        unique[candidate.key] = replace(
            candidate if candidate.score > kept.score else kept,
            kind=kept.kind or candidate.kind,
        )
    ordered = sorted(unique.values(), key=lambda item: (-item.score, item.key))
    kept_pages = ordered[:CANDIDATES_PER_SOURCE]
    if len(ordered) > CANDIDATES_PER_SOURCE and not any(item.kind for item in kept_pages):
        # The bound is applied by score, and a kind signal is a flat 0.9 while any one body word
        # scores 1.0. On a real library (414 segment pages, hundreds of pages repeating the word)
        # the typed constraint is therefore cut here, before selection can reserve its slot.
        named = next((item for item in ordered if item.kind), None)
        if named is not None:
            kept_pages[-1] = named
            kept_pages.sort(key=lambda item: (-item.score, item.key))
    return kept_pages, len(ordered) > CANDIDATES_PER_SOURCE


# --- Candidate retrieval per authority --------------------------------------------------


def _native_candidates(
    context: KnowledgeRequestContext, probe: Probe, *, include_source_backed: bool
) -> tuple[list[Candidate], bool]:
    """Native page candidates from the title/body/alias/role/owner and claim indexes."""

    pages = (
        scoped(BrainPage, context)
        .filter(status=BrainPage.Status.ACCEPTED, source_projection_id__isnull=True)
        .exclude(page_type__in=("index", "outcome"))
    )
    scores: dict[uuid.UUID, float] = defaultdict(float)
    truncated = False
    fields = (
        ("title", Lower("title"), 3.0),
        ("body", Lower("body"), 1.0),
        (
            "aliases",
            Lower(
                Coalesce(
                    KeyTextTransform("aliases", "facets"),
                    Value("", output_field=TextField()),
                )
            ),
            2.6,
        ),
        (
            "roles",
            Lower(
                Coalesce(
                    Cast("roles", TextField()),
                    Value("", output_field=TextField()),
                    output_field=TextField(),
                )
            ),
            1.6,
        ),
        ("owner", Lower(Coalesce("author_ref", Value(""), output_field=TextField())), 0.7),
    )
    for name, expression, weight in fields:
        # The body is prose and the only long field probed: a word-similarity probe there makes
        # the trigram index yield every row that shares one common trigram ("buying" shares
        # ``ing`` with "pricing"), which measured 843 ms over 105K pages for no result. Body
        # matching therefore uses the substring arm (term and stem) only; a misspelling is still
        # proposed from the short fields — title, aliases, roles, owner and claims — where the
        # same similarity probe is precise.
        field_probe = (
            Probe(variants=probe.variants, similar=(), kinds=(), roles=())
            if name == "body"
            else probe
        )
        rows, cut = _probe(pages.annotate(_probe=expression).values("id", "_probe"), field_probe)
        truncated = truncated or cut
        for row in rows:
            scores[row["id"]] += weight * _text_score(row["_probe"], field_probe)
            scores.setdefault(row["id"], 0.0)
    claims = scoped(BrainClaim, context).filter(
        status=BrainClaim.Status.ACCEPTED,
        page__status=BrainPage.Status.ACCEPTED,
        page__source_projection_id__isnull=True,
    )
    # A claim is body text: substring only. Its word-similarity arm made this probe 1.7 s on the
    # real organization (one common trigram matches most claims), and the ranker cannot use a
    # claim match on an entity document anyway.
    rows, cut = _probe(
        claims.annotate(_probe=Lower("text")).values("id", "page_id", "_probe"),
        Probe(variants=probe.variants, similar=(), kinds=(), roles=()),
    )
    truncated = truncated or cut
    for row in rows:
        scores[row["page_id"]] += 1.4 * _text_score(row["_probe"], probe)
        scores.setdefault(row["page_id"], 0.0)
    kind_matched: set[uuid.UUID] = set()
    if probe.kinds:
        # Equality on the closed page-type vocabulary, not a substring: ``ok_brain_page_state_idx``
        # is (organization, page_type, status), so this leg is an index range read capped at
        # ``PROBE_ROWS``. A LIKE over the type column would read every row of the organization.
        rows = list(
            pages.filter(page_type__in=probe.kinds).order_by().values("id")[: PROBE_ROWS + 1]
        )
        truncated = truncated or len(rows) > PROBE_ROWS
        for row in rows[:PROBE_ROWS]:
            scores[row["id"]] += 0.9
            scores.setdefault(row["id"], 0.0)
            kind_matched.add(row["id"])
    if probe.roles:
        roles_text = Lower(
            Coalesce(
                Cast("roles", TextField()),
                Value("", output_field=TextField()),
                output_field=TextField(),
            )
        )
        rows, cut = _probe(
            pages.annotate(_probe=roles_text).values("id", "_probe"),
            Probe(variants=probe.roles, similar=(), kinds=(), roles=()),
        )
        truncated = truncated or cut
        for row in rows:
            scores[row["id"]] += 1.6
            scores.setdefault(row["id"], 0.0)
    candidates = [
        Candidate(
            key=f"brain:{page_id}",
            authority="native",
            # A page reached only through a claim or a kind still competes for a slot.
            score=scores.get(page_id) or 1.0,
            page_id=page_id,
            kind=page_id in kind_matched,
        )
        for page_id in scores
    ]
    ranked, cut = _rank(candidates)
    return ranked, truncated or cut


def _entity_candidates(
    context: KnowledgeRequestContext, probe: Probe
) -> tuple[list[Candidate], dict[uuid.UUID, float], bool]:
    """Accepted projections whose stored search document matches, mapped to page identity.

    The second element maps each matched projection's id to its score, so ``collect`` can offer
    the native mirror of the same page when Aria's native rows are the caller's shape.
    """

    projections = scoped(AcceptedKnowledgeProjection, context).filter(
        status=AcceptedKnowledgeProjection.Status.ACTIVE, current_revision_id__isnull=False
    )
    # ``search_document`` is kilobytes of stored payload: the word-similarity arm made this probe
    # 990-2,002 ms on the real organization (the LIKE-only plan is 5.6-7.9 ms and stops at the cap).
    rows, truncated = _probe(
        projections.annotate(_probe=F("search_document")).values(
            "id", "current_revision_id", "_probe"
        ),
        Probe(variants=probe.variants, similar=(), kinds=(), roles=()),
    )
    revisions = {
        row["current_revision_id"]: row for row in rows if row["current_revision_id"] is not None
    }
    if not revisions:
        return [], {}, truncated
    keys = {
        row["revision_id"]: row["identity_key"]
        for row in scoped(AcceptedKnowledgeIdentityKey, context)
        .filter(revision_id__in=list(revisions))
        .values("revision_id", "identity_key")
        if row["identity_key"]
    }
    candidates = [
        Candidate(
            key=keys[revision_id],
            authority="entity",
            score=_text_score(row["_probe"], probe),
        )
        for revision_id, row in revisions.items()
        if revision_id in keys
    ]
    mirrors = {row["id"]: _text_score(row["_probe"], probe) for row in rows}
    ranked, cut = _rank(candidates)
    return ranked, mirrors, truncated or cut


def _native_mirrors(
    context: KnowledgeRequestContext, scores: dict[uuid.UUID, float]
) -> tuple[list[Candidate], bool]:
    """The native pages that mirror matched accepted projections, for Aria's native row read.

    A source-backed page keeps its readable title and claim text in the accepted source, not on
    the Brain page, so the projection's stored search document is the only indexed text that can
    propose it. The mirror rows are bounded by the same probe cap.
    """

    rows = list(
        scoped(BrainPage, context)
        .filter(status=BrainPage.Status.ACCEPTED, source_projection_id__in=list(scores))
        .order_by()
        .values("id", "source_projection_id")[: PROBE_ROWS + 1]
    )
    candidates = [
        Candidate(
            key=f"brain:{row['id']}",
            authority="native",
            score=scores.get(row["source_projection_id"], 1.0),
            page_id=row["id"],
        )
        for row in rows[:PROBE_ROWS]
    ]
    ranked, cut = _rank(candidates)
    return ranked, len(rows) > PROBE_ROWS or cut


def _article_candidates(
    context: KnowledgeRequestContext, probe: Probe
) -> tuple[list[Candidate], bool]:
    """Authored articles whose payload title matches; the 0017 index serves the lowered title."""

    rows, truncated = _probe(
        article_rows(context)
        .annotate(_probe=Lower(KeyTextTransform("title", "payload")))
        .values("id", "knowledge_object__source_ref", "_probe"),
        probe,
    )
    candidates = [
        Candidate(
            key=f"article:{row['knowledge_object__source_ref']}",
            authority="article",
            score=_text_score(row["_probe"], probe),
        )
        for row in rows
        if row["knowledge_object__source_ref"]
    ]
    ranked, cut = _rank(candidates)
    return ranked, truncated or cut


def _document_candidates(
    context: KnowledgeRequestContext, probe: Probe
) -> tuple[list[Candidate], bool]:
    """Playbooks whose title matches; a motion brief is titled by its playbook."""

    playbooks = scoped(Playbook, context).filter(status="active")
    rows, truncated = _probe(
        playbooks.annotate(_probe=Lower("title")).values("slug", "_probe"), probe
    )
    candidates = [
        Candidate(
            key=f"playbook:{row['slug']}",
            authority="playbook",
            score=_text_score(row["_probe"], probe),
        )
        for row in rows
    ]
    if not candidates:
        return [], truncated
    selected = {candidate.key.split(":", 1)[1] for candidate in candidates}
    brief_rows = list(
        document_rows(context, brief=True)
        .filter(playbook__slug__in=selected)
        .order_by()
        .values("brief_ref", "playbook__slug")[: PROBE_ROWS + 1]
    )
    for row in brief_rows:
        candidates.append(
            Candidate(
                key=f"motion_brief:{row['brief_ref']}",
                authority="motion_brief",
                score=0.5,
            )
        )
    ranked, cut = _rank(candidates)
    return ranked, truncated or cut


# --- Coverage --------------------------------------------------------------------------


@dataclass(frozen=True)
class Coverage:
    """The page populations each authority's index covers, or ``None`` when uncounted."""

    native_pages: int | None
    entity_pages: int | None
    other_pages: int | None

    @property
    def known(self) -> bool:
        """True only when every population was counted: the wire carries one coverage label."""

        return (
            self.native_pages is not None
            and self.entity_pages is not None
            and self.other_pages is not None
        )


def _count_native(context: KnowledgeRequestContext) -> int:
    return (
        scoped(BrainPage, context)
        .filter(status=BrainPage.Status.ACCEPTED, source_projection_id__isnull=True)
        .exclude(page_type__in=("index", "outcome"))
        .count()
    )


def _count_entity(context: KnowledgeRequestContext) -> int:
    eligible = _eligible_projections(context, using=current_tenant_db_alias())
    return (
        scoped(AcceptedKnowledgeIdentityKey, context)
        .filter(revision_id__in=eligible.values("current_revision_id"))
        .values("identity_key")
        .distinct()
        .count()
    )


def _count_articles(context: KnowledgeRequestContext) -> int:
    return (
        live_sources(context)
        .filter(
            provider_key=ARTICLE_PROVIDER_KEY,
            object_type=ARTICLE_OBJECT_TYPE,
            current_revision_id__isnull=False,
        )
        .count()
    )


def _count_documents(context: KnowledgeRequestContext) -> int:
    return document_rows(context).count()


def _count_briefs(context: KnowledgeRequestContext) -> int:
    return document_rows(context, brief=True).count()


def coverage(context: KnowledgeRequestContext, *, fingerprint: str | None, alias: str) -> Coverage:
    """The populations behind the searched counts, cached per (database, organization, version).

    The counts cannot change without a guarded write, which bumps the library fingerprint, so a
    cached value is valid until the fingerprint moves (or the TTL expires, which covers a rolling
    deploy that mixes old and new code).

    A miss makes ONE attempt with one budget (``COVERAGE_REQUEST_MS``) armed from its remaining
    time before every count, inside the read leg's transaction: a cancelled count rolls back to the
    attempt's savepoint, so the transaction stays usable. Only ``57014`` degrades to an unknown
    population — the results found are still served, no count is invented, and the unknown is not
    cached, so the next search tries again on pages this attempt left warm. Every other database
    error reaches the catalog's search-only 503 as :class:`SearchUnavailable`.
    """

    key = (
        f"library-search:coverage:{alias}:{context.organization_id}:{fingerprint}"
        if fingerprint is not None
        else None
    )
    cached = cache.get(key) if key is not None else None
    if isinstance(cached, dict):
        return Coverage(**cached)
    with connections[alias].cursor() as cursor:
        cursor.execute("SELECT current_setting('statement_timeout')")
        previous_timeout = cursor.fetchone()[0]
    deadline = time.monotonic() + COVERAGE_REQUEST_MS / 1000.0
    counts: list[int] = []
    # Resolved on every call, so one arm covers the whole attempt rather than each statement: a
    # single arm read once at import would give every count its own window and multiply the bound.
    legs = (_count_native, _count_entity, _count_articles, _count_documents, _count_briefs)

    def count_population(leg) -> None:
        with connections[alias].cursor() as cursor:
            cursor.execute(
                "SELECT set_config('statement_timeout', %s, true)",
                [str(_remaining_ms(deadline, COVERAGE_REQUEST_MS))],
            )
        counts.append(leg(context))

    try:
        with transaction.atomic(using=alias):
            for leg in legs:
                count_population(leg)
    except OperationalError as exc:
        # The savepoint rolled back as the error escaped ``atomic``, which is what makes the
        # connection usable again (Postgres aborted the transaction even though Django's
        # ``needs_rollback`` had not noticed yet) — and it also reverted the attempt's bound.
        if not _cancelled(exc):
            raise SearchUnavailable("The library populations could not be counted") from exc
        _coverage_unknown(context, fingerprint)
        return Coverage(native_pages=None, entity_pages=None, other_pages=None)
    # A released savepoint keeps the attempt's ``SET LOCAL``, so the caller's bound is written back.
    with connections[alias].cursor() as cursor:
        cursor.execute("SELECT set_config('statement_timeout', %s, true)", [previous_timeout])
    result = Coverage(
        native_pages=counts[0],
        entity_pages=counts[1],
        other_pages=sum(counts[2:]),
    )
    if key is not None:
        try:
            cache.set(key, result.__dict__, COVERAGE_TTL_SECONDS)
        except Exception:  # a cache outage must not take the read down
            logger.warning(
                "coverage cache unavailable for organization %s", context.organization_id
            )
    return result


# --- The two stages --------------------------------------------------------------------


def _verify_bound_ms(deadline: float | None, reserve_ms: int = DOCS_RESERVE_MS) -> int:
    """The bound for one verified page: its own cap, minus the answer phase's reserve."""

    if deadline is None:
        return VERIFY_PAGE_MS
    remaining = int((deadline - time.monotonic()) * 1000) - reserve_ms
    return max(1, min(VERIFY_PAGE_MS, remaining))


def _verification_order(
    candidates: list[Candidate], limit: int, max_pages: int = VERIFY_MAX_PAGES
) -> list[Candidate]:
    """The pages to verify: one named kind, one per authority, then global score, inside the prefix.

    A question that names a page kind reserves one slot for the best page of that kind before the
    per-authority floor. The kind signal is a flat 0.9 while any one body word scores 1.0, so
    without the reservation a typed constraint never reaches a three-slot prefix on a real library
    (measured: the word "segment" answered nothing over 414 segment pages). The reserved page
    counts toward its own authority's floor, so the floor still hands its slot to another
    authority rather than seating a second page of the same one.

    ``max_pages`` widens the prefix for a caller that judges more pages than it shows (the Brain
    finder verifies up to fifteen so its judge has a field to order); every other caller keeps
    ``VERIFY_MAX_PAGES``.
    """

    ordered = sorted(candidates, key=lambda item: (-item.score, item.key))
    prefix = min(len(ordered), max(2, min(limit, max_pages)))
    chosen: dict[str, Candidate] = {}
    per_authority: dict[str, int] = defaultdict(int)
    named = next((candidate for candidate in ordered if candidate.kind), None)
    if named is not None:
        chosen[named.key] = named
        per_authority[named.authority] += 1
    for candidate in ordered:
        if len(chosen) >= prefix:
            break
        if per_authority[candidate.authority] < VERIFY_FLOOR_PER_AUTHORITY:
            chosen[candidate.key] = candidate
            per_authority[candidate.authority] += 1
    for candidate in ordered:
        if len(chosen) >= prefix:
            break
        chosen.setdefault(candidate.key, candidate)
    return sorted(chosen.values(), key=lambda item: (-item.score, item.key))


def members_for(context: KnowledgeRequestContext, keys: Iterable[str]) -> dict[str, list]:
    """The claim members of the selected entity pages, read in two statements (the verifier batch).

    One statement reads the identity-key rows that name the selected page keys, one reads the
    eligible claim rows for exactly those revisions; the verifier then receives each page's members
    through its existing shared-batch window, so it does not scan members per page.
    """

    selected = [key for key in dict.fromkeys(keys) if key.startswith("entity:")]
    if not selected:
        return {}
    pairs = list(
        scoped(AcceptedKnowledgeIdentityKey, context)
        .filter(identity_key__in=selected)
        .values("identity_key", "revision_id")
    )
    if not pairs:
        return {}
    by_revision = {row["revision_id"]: row["identity_key"] for row in pairs}
    rows = claim_metadata_rows(context, indexed=True).filter(id__in=list(by_revision))
    found: dict[str, list] = defaultdict(list)
    for row in rows:
        meta = ClaimMeta.model_validate(row)
        found[by_revision[meta.id]].append(meta)
    return dict(found)


def collect(
    context: KnowledgeRequestContext,
    query: str,
    *,
    include_source_backed: bool,
    deadline: float | None = None,
) -> CandidateSet:
    """Every authority's candidates for ``query``, bounded per authority.

    The whole probe run shares one savepoint: a statement the database cancelled rolls back to it,
    its bound is re-issued (a rollback reverts a ``SET LOCAL`` written after the savepoint), and the
    next leg runs. No other database error is caught. ``include_source_backed`` is true for Aria's
    read and false for the library box, whose population represents such a page as its entity.
    """

    probe = probe_for(query)
    if not probe.usable:
        return CandidateSet(candidates=[], truncated=False, probed=False, matched=0)
    alias = current_tenant_db_alias()
    truncated = False
    candidates: list[Candidate] = []
    started = time.monotonic()
    previous = _capture_settings(alias)
    savepoint = connections[alias].savepoint()
    _apply_settings(alias, previous, timeout_ms=_remaining_ms(deadline, CANDIDATE_STATEMENT_MS))

    def rollback_and_rearm() -> None:
        connections[alias].savepoint_rollback(savepoint)
        _apply_settings(alias, previous, timeout_ms=_remaining_ms(deadline, CANDIDATE_STATEMENT_MS))

    def run(leg) -> None:
        nonlocal truncated
        found, cut = leg()
        truncated = truncated or cut
        candidates.extend(found)

    try:

        def native_leg():
            return _native_candidates(context, probe, include_source_backed=include_source_backed)

        def entity_leg():
            if include_source_backed and candidates:
                return [], False
            found, mirrors, cut = _entity_candidates(context, probe)
            if include_source_backed and mirrors:
                extra, extra_cut = _native_mirrors(context, mirrors)
                return [*found, *extra], cut or extra_cut
            return found, cut

        legs = [
            native_leg,
            entity_leg,
            lambda: ([], False) if (include_source_backed and candidates) else _article_candidates(context, probe),
            lambda: ([], False) if (include_source_backed and candidates) else _document_candidates(context, probe),
        ]
        for leg in legs:
            if _expired(deadline):
                truncated = True
                break
            try:
                run(leg)
            except CandidateProbeExceeded as exc:
                rollback_and_rearm()
                truncated = True
                _degraded(context, "probe", exc, started, deadline)
            except OperationalError as exc:
                if not _cancelled(exc):
                    raise
                rollback_and_rearm()
                truncated = True
                _degraded(context, "probe", exc, started, deadline)
    except BaseException:
        # A foreign failure leaves the read to fail; do not run statements on a dead transaction.
        raise
    if not _release_bounded_savepoint(alias, savepoint, previous, context, "probe", started, deadline):
        candidates.clear()
        truncated = True
    ordered = sorted(candidates, key=lambda item: (-item.score, item.key))
    bound = CANDIDATES_PER_SOURCE * 4
    return CandidateSet(
        candidates=ordered[:bound],
        # The cross-authority bound is a bound too: a page it drops was proposed and not kept.
        truncated=truncated or len(ordered) > bound,
        probed=True,
        matched=len(ordered),
    )


def verify(
    context: KnowledgeRequestContext,
    candidates: Iterable[Candidate],
    *,
    budget: Budget,
    opening: str | None,
    limit: int = 10,
    deadline: float | None = None,
    vocabulary: dict[str, str] | None = None,
    max_pages: int | None = None,
    reserve_ms: int | None = None,
) -> Verification:
    """Verify the selected pages; drop the ones the verifier refuses.

    One savepoint covers the loop. A cancelled page rolls back to it, its per-page bound is
    re-issued, and the page is counted unread; the verified pages are Python objects and survive
    the rollback. Only ``57014`` is caught here; every other database error reaches the caller.

    ``opening`` is the library fingerprint read when the search opened. It is used only to tell a
    page-level expiry (drop that page, report the read incomplete) from a library-level change
    (re-raise the catalog's 409). Aria's read passes ``None`` and is always degraded rather than
    refused.

    ``reserve_ms`` is the time each page bound leaves for the caller's answer phase. The library
    box keeps ``DOCS_RESERVE_MS`` for its document step; the Brain finder, whose answer phase is
    its judge with its own deadline, keeps less.
    """

    resolved_max_pages = VERIFY_MAX_PAGES if max_pages is None else max_pages
    resolved_reserve_ms = DOCS_RESERVE_MS if reserve_ms is None else reserve_ms
    alias = current_tenant_db_alias()
    selection = _verification_order(list(candidates), limit, resolved_max_pages)
    outcome = Verification()
    if not selection:
        return outcome
    if operation_proofs(context) is None:
        context = enable_request_memo(replace(context))
        begin_operation_proofs(context, opening or "")
    native_ids = [candidate.page_id for candidate in selection if candidate.authority == "native" and candidate.page_id]
    answered = 0
    labels = vocabulary
    previous = _capture_settings(alias)
    savepoint = connections[alias].savepoint()
    started = time.monotonic()
    native_roots: dict[uuid.UUID, Root] = {}
    if native_ids and not budget.expired() and not _expired(deadline):
        try:
            with connections[alias].cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    [str(_verify_bound_ms(deadline, resolved_reserve_ms))],
                )
            native_roots = {
                row["id"]: Root.model_validate(row)
                for row in native_library(context)
                .filter(id__in=native_ids)
                .annotate(kind=F("page_type"))
                .values("id", "title", "slug", "kind", "created_at", "updated_at", "as_of", "folder", "source_projection_id", "roles")
            }
        except OperationalError as exc:
            if not _cancelled(exc):
                raise
            connections[alias].savepoint_rollback(savepoint)
            with connections[alias].cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    [str(_verify_bound_ms(deadline, resolved_reserve_ms))],
                )
            _degraded(context, "native_roots", exc, started, deadline)
            native_roots = {}
    try:
        members = members_for(
            context, [candidate.key for candidate in selection if candidate.authority == "entity"]
        )
    except OperationalError as exc:
        if not _cancelled(exc):
            raise
        connections[alias].savepoint_rollback(savepoint)
        with connections[alias].cursor() as cursor:
            cursor.execute(
                "SELECT set_config('statement_timeout', %s, true)",
                [str(_verify_bound_ms(deadline, resolved_reserve_ms))],
            )
        _degraded(context, "members", exc, started, deadline)
        members = {}
    candidate_text_allowance = budget.text_bytes
    try:
        for position, candidate in enumerate(selection):
            if budget.expired() or budget.rows <= 0 or _expired(deadline):
                outcome.complete = False
                break
            budget.text_bytes = candidate_text_allowance
            with connections[alias].cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    [str(_verify_bound_ms(deadline, resolved_reserve_ms))],
                )
            try:
                page = verify_page(
                    context,
                    VerificationProgress(selector=Selector(page_key=candidate.key)),
                    budget,
                    members=members.get(candidate.key),
                    native_root=native_roots.get(candidate.page_id),
                )
                if page is None:
                    outcome.complete = False
                    outcome.unread += 1
                    continue
                if labels is None:
                    labels = load_organization_labels(context.organization_id)
                entry = verified_entry(context, page, vocabulary=labels)
            except KnowledgeNotFound:
                answered += 1
                continue
            except CatalogChanged:
                if opening is not None and fingerprint(context) != opening:
                    raise
                outcome.complete = False
                outcome.unread += 1
                continue
            except OperationalError as exc:
                if not _cancelled(exc):
                    raise
                connections[alias].savepoint_rollback(savepoint)
                # The rollback reverted the page bound (it was set after the savepoint).
                with connections[alias].cursor() as cursor:
                    cursor.execute(
                        "SELECT set_config('statement_timeout', %s, true)",
                        [str(_verify_bound_ms(deadline, resolved_reserve_ms))],
                    )
                outcome.complete = False
                outcome.unread += 1
                _degraded(context, f"verify:{candidate.authority}", exc, started, deadline)
                continue
            outcome.verified.append((candidate, page, entry))
    except BaseException:
        raise
    if not _release_bounded_savepoint(alias, savepoint, previous, context, "verify:release", started, deadline):
        outcome.verified.clear()
        outcome.complete = False
        outcome.unread = len(selection)
        answered = 0
    if outcome.complete:
        outcome.complete = len(outcome.verified) + answered >= len(selection)
    if not outcome.complete:
        outcome.unread = max(outcome.unread, len(selection) - len(outcome.verified) - answered)
    return outcome


def claim_texts(
    context: KnowledgeRequestContext, page_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[str]]:
    """Accepted claim text for the verified native pages, in one bounded read."""

    keys = list(dict.fromkeys(page_ids))
    if not keys:
        return {}
    found: dict[uuid.UUID, list[str]] = defaultdict(list)
    for page_id, text in (
        scoped(BrainClaim, context)
        .filter(status=BrainClaim.Status.ACCEPTED, page_id__in=keys)
        .order_by("page_id", "id")
        .values_list("page_id", "text")
    ):
        found[page_id].append(text)
    return dict(found)


def opening_fingerprint(context: KnowledgeRequestContext) -> str | None:
    """The library version when the search opened, or ``None`` when this database has no guard.

    The version guard is installed by a migration; a ``--no-migrations`` test database has
    none. Without it a page-level expiry cannot be told apart from a library-wide change, so
    the search degrades (it reports an incomplete read) instead of refusing a question. The
    unavailability is logged, never silent.
    """

    try:
        return fingerprint(context)
    except CatalogChanged:
        logger.warning(
            "library version guard unavailable for a search read on %s",
            current_tenant_db_alias(),
        )
        return None


def page_rows(
    context: KnowledgeRequestContext, page_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, BrainPage]:
    """The native page rows behind verified native candidates, in one bounded read."""

    keys = list(dict.fromkeys(page_ids))
    if not keys:
        return {}
    return {page.id: page for page in _accepted_pages(context).filter(id__in=keys)}


def alias_views(context: KnowledgeRequestContext, pages: list[BrainPage]):
    """The source views for candidate pages, read the way the catalog reads them."""

    if not pages:
        return set(), {}
    return _source_views(context, pages, using=current_tenant_db_alias(), now=timezone.now())


def budget_for(started: float) -> Budget:
    """The verification allowance for one search, measured from the request's own start."""

    return Budget(deadline=started + SEARCH_REQUEST_SECONDS)
