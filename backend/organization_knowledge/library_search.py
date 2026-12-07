"""Whole-library search: find a page the way a person remembers it.

The library list used to search by scanning a window of the most recent revisions for the
typed text, so a page outside the window ended at "No matches in this window". A later read
answered from the whole library, but only by verifying every catalog page first, which cannot
finish at library scale (its request budget is spent at a few hundred pages). This module
answers from a bounded candidate set instead:

* the indexes propose pages (:mod:`library_candidates`), and only the proposed pages are
  verified, through the catalog's own verifier — so a page the actor cannot read is never in
  the corpus, and no title, snippet or count comes from an unverified page;
* every verified page becomes a small metadata document; native Brain pages also retain
  their title, aliases, owner, roles, body and accepted claims;
* the question is reduced to its content words, and each word is matched by spelling,
  by stem ("suppression" finds "suppress"), by prefix ("north" finds "Northwind"), by a close
  misspelling ("supression") and by the library's own related words ("never contact"
  finds "suppress");
* pages are ranked by how much of the question they cover, rare words counting more, and a
  title or alias hit counting more than a body hit;
* the reply says how the question was read and how many pages were looked through, and it says
  when the candidate set was cut or a page could not be verified. An empty reply is an honest
  "nothing" only when the read could look (`searched.complete`).
"""

from __future__ import annotations

import logging
import math
import re
import time
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field

from . import wiki_catalog_contracts as wire
from ._wiki_catalog_identity_refs import IdentityFormat, identity_scope
from ._wiki_catalog_sources import enable_request_memo, read_leg
from tenancy.connection_manager import current_tenant_db_alias
from .brain_links import BRAIN_KEY_PREFIX
from .brain_ontology import accepted_roles
from .brain_reads import _native_page_available, _owner_label, _page_aliases, _page_row
from .models import BRAIN_PAGE_TYPES
from .services import KnowledgeRequestContext, KnowledgeServiceError, _validate_context

logger = logging.getLogger(__name__)

MAX_QUERY_CHARS = 200
DEFAULT_LIMIT = 20
MAX_LIMIT = 50
MAX_TERMS = 8

Key = Annotated[str, Field(min_length=1, max_length=700)]
Count = Annotated[int, Field(ge=0, strict=True)]

# --- Words -----------------------------------------------------------------------------

_TOKEN = re.compile(r"[a-z0-9]+")
_WORD = re.compile(r"\w+")
_WIKILINK = re.compile(r"\[\[([^\[\]|\n]+?)(?:\|([^\[\]\n]+?))?\]\]")
_MARKDOWN_LINK = re.compile(r"\[([^\]\n]+)\]\((?:[^)\s]+)\)")
_EMPHASIS = re.compile(r"(\*\*|__|`)")
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")

#: Words that carry no topic when a person asks a question. They are dropped from the
#: query only; a page that holds them is still matched on its other words.
_STOP = frozenset(
    "a about all also am an and any are as at be been but by can could did do does for from "
    "get got had has have how i if in into is it its just like me more most my no not of on "
    "or our out say says should so some than that the their them then there these they this "
    "to up us was we were what whats when where which who whom why will with would you your "
    "tell know sure much many find show give need want look looking page pages anything "
    "something everything thing things stuff info information compare compared comparing "
    "comparison versus vs different differ differs difference differences between".split()
)

#: Everyday phrasing mapped to the words the Brain files things under. These are generic
#: sales-and-operations idioms, never one organization's names: a tenant's own names come
#: from its own pages.
_IMPLIED_PHRASES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (
        (
            "never contact",
            "do not contact",
            "dont contact",
            "don't contact",
            "not contact",
            "stop emailing",
            "stop contacting",
            "not email",
            "never email",
            "dont email",
            "don't email",
            "do not send",
            "never send",
            "off limits",
            "off-limits",
            "blocklist",
            "block list",
            "dnc",
        ),
        ("suppress", "exclude", "opt", "unsubscribe"),
    ),
    (("opt out", "opted out", "unsubscribed"), ("opt", "unsubscribe", "exclude", "suppress")),
    (
        (
            "who owns",
            "owner of",
            "who is responsible",
            "who's responsible",
            "in charge",
            "accountable",
        ),
        ("owner",),
    ),
    (("how long", "how often", "how many days"), ("days", "default")),
    (
        (
            "how long do we hold",
            "how long do we wait",
            "wait before",
            "contacting again",
            "contact again",
            "re-contact",
            "recontact",
            "hold a company",
            "touch again",
        ),
        ("cooldown",),
    ),
    (("how fast", "how quick", "turnaround", "response time", "reply speed"), ("sla",)),
    (("go wrong", "failing", "broken"), ("incident", "bounce", "fail")),
    (("are we allowed", "must we", "policy"), ("gate", "standard", "rule")),
)

_SUFFIXES = (
    "ership",
    "ations",
    "ation",
    "ments",
    "ment",
    "ings",
    "ing",
    "ions",
    "ion",
    "ers",
    "er",
    "ies",
    "ied",
    "ed",
    "es",
    "s",
    "ly",
)


def fold(text: str) -> str:
    """Lowercase, accent-free text, so "João" and "joao" are one word."""

    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def tokens(text: str) -> list[str]:
    return _TOKEN.findall(fold(text))


def stem(word: str) -> str:
    """A light suffix stripper: enough that "suppression", "suppressed" and "suppress" meet."""

    if len(word) <= 3 or word.isdigit():
        return word
    for suffix in _SUFFIXES:
        floor = 4 if suffix in ("ion", "ions", "ation", "ations") else 3
        if not word.endswith(suffix) or len(word) - len(suffix) < floor:
            continue
        base = word[: -len(suffix)]
        if suffix in ("ies", "ied"):
            return base + "y"
        if suffix == "s" and word.endswith(("ss", "us", "is")):
            continue
        if suffix == "es" and not base.endswith(
            ("s", "x", "z", "ch", "sh", "c", "g", "v", "r", "t", "n")
        ):
            continue
        word = base
        break
    if len(word) > 3 and word.endswith("e"):
        word = word[:-1]
    return word


def edit_distance(a: str, b: str, limit: int) -> int:
    """Damerau-Levenshtein (an adjacent swap counts once), stopping early past ``limit``."""

    if a == b:
        return 0
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    previous2: list[int] | None = None
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i] + [0] * len(b)
        row_min = current[0]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            value = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost)
            if previous2 is not None and i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                value = min(value, previous2[j - 2] + 1)
            current[j] = value
            row_min = min(row_min, value)
        if row_min > limit:
            return limit + 1
        previous2, previous = previous, current
    return previous[-1]


def typo_allowance(word: str) -> int:
    """How many wrong letters a word of this length can carry and still be itself."""

    if len(word) <= 3:
        return 0
    return 1 if len(word) <= 6 else 2


def plain_wikitext(text: str) -> str:
    """Page markup as a reader would say it: ``[[Customer truth]]`` becomes "Customer truth"."""

    out = _WIKILINK.sub(lambda m: (m.group(2) or m.group(1)).strip(), str(text or ""))
    out = _MARKDOWN_LINK.sub(lambda m: m.group(1), out)
    return _EMPHASIS.sub("", out)


# --- Documents -------------------------------------------------------------------------

#: How much a hit in each part of a page is worth.
FIELD_WEIGHT = {
    "title": 3.0,
    "alias": 2.6,
    "role": 1.6,
    "claim": 1.4,
    "body": 1.0,
    "type": 0.9,
    "owner": 0.7,
}
#: A field that can make a page a hit on its own, without other words backing it.
_STRONG_FIELDS = ("title", "alias")


@dataclass
class LibraryDoc:
    key: str
    title: str
    kind: Literal["native", "entity", "article", "playbook", "motion_brief"]
    type_label: str
    aliases: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    body: str = ""
    claims: tuple[str, ...] = ()
    owner: str = ""
    recorded_at: datetime | None = None
    #: The accepted page (and its source view) a native document was built from, so a reader
    #: that wants the page row does not read the page a second time.
    page: object | None = field(default=None, repr=False, compare=False)
    source: object | None = field(default=None, repr=False, compare=False)
    #: stem -> best field weight on this page; built once by ``analyze``.
    weights: dict[str, float] = field(default_factory=dict)
    strong: frozenset[str] = frozenset()
    title_stems: tuple[str, ...] = ()
    folded_title: str = ""

    def analyze(self) -> LibraryDoc:
        weights: dict[str, float] = {}
        strong: set[str] = set()

        def add(text: str, name: str) -> list[str]:
            found = [stem(t) for t in tokens(text)]
            weight = FIELD_WEIGHT[name]
            for s in found:
                if weight > weights.get(s, 0.0):
                    weights[s] = weight
                if name in _STRONG_FIELDS:
                    strong.add(s)
            return found

        self.title_stems = tuple(add(plain_wikitext(self.title), "title"))
        for alias in self.aliases:
            add(alias, "alias")
        for role in self.roles:
            add(role, "role")
        for claim in self.claims:
            add(plain_wikitext(claim), "claim")
        add(plain_wikitext(self.body), "body")
        # A page is also found by the kind of page it is: "buying signals" finds the pages filed as
        # Buying Signal even when each is titled for its own subject ("New Hire") and says nothing
        # of buying signals in its body. Weighted below the body, so a page that names the words
        # still outranks a page that is only of that kind.
        add(self.type_label, "type")
        if self.owner:
            add("owner " + self.owner, "owner")
        self.weights = weights
        self.strong = frozenset(strong)
        self.folded_title = " ".join(tokens(plain_wikitext(self.title)))
        return self


class LibraryHit(wire.Closed):
    page_key: Key
    title: wire.Text
    kind: Literal["native", "entity", "article", "playbook", "motion_brief"]
    type_label: wire.Text
    quality: Literal["exact", "close", "related"]
    matched: list[wire.Text]
    snippet: str | None = None
    #: [start, end) character offsets into ``snippet`` of the words that matched.
    highlights: list[list[int]] = Field(default_factory=list)
    owner: wire.Text | None = None
    recorded_at: str | None = None


class LibrarySearchReading(wire.Closed):
    """How the question was read, so a reader can see a correction rather than trust it."""

    terms: list[wire.Text]
    #: [typed word, the word it was read as] pairs for a misspelling that was repaired.
    corrected: list[list[str]] = Field(default_factory=list)
    #: Words the library files the same idea under, looked for in addition to the typed ones.
    related: list[wire.Text] = Field(default_factory=list)


class LibrarySearchCoverage(wire.Closed):
    """The populations the answer was read from — and never a zero standing in for unknown."""

    #: Indexed pages of each authority, or null when the bounded count attempt was cancelled.
    native_pages: Count | None
    entity_pages: Count | None
    entity_pages_unread: Count
    #: Whether the search itself covered the library; a missing count does not change this.
    complete: bool
    other_pages: Count | None
    #: "known" only when every population above was counted.
    coverage: Literal["known", "unknown"]
    revision: str | None = None


class LibrarySearch(wire.Closed):
    query: str
    reading: LibrarySearchReading
    results: list[LibraryHit]
    total_matches: Count
    searched: LibrarySearchCoverage
    elapsed_ms: Count


# --- Ranking ---------------------------------------------------------------------------


@dataclass
class _Match:
    weight: float
    kind: Literal["exact", "prefix", "typo", "related"]


@dataclass
class _Term:
    word: str
    stem: str
    matches: dict[str, _Match] = field(default_factory=dict)
    idf: float = 0.0


@dataclass
class Ranked:
    doc: LibraryDoc
    score: float
    quality: Literal["exact", "close", "related"]
    matched_fields: list[str]
    matched_stems: set[str]


@dataclass
class Outcome:
    terms: list[_Term]
    ranked: list[Ranked]
    corrected: list[tuple[str, str]]
    related: list[str]
    display: dict[str, str]


def _display_forms(docs: list[LibraryDoc]) -> dict[str, str]:
    """A readable spelling for each stem, taken from the library's own titles first."""

    display: dict[str, str] = {}
    for doc in docs:
        for word in tokens(plain_wikitext(doc.title)):
            display.setdefault(stem(word), word)
    for doc in docs:
        for source in (doc.body, *doc.claims):
            for word in tokens(plain_wikitext(source)):
                display.setdefault(stem(word), word)
    return display


def _query_terms(query: str) -> list[str]:
    words = tokens(query)
    content = [w for w in words if w not in _STOP and len(w) >= 2]
    if not content:
        content = [w for w in words if len(w) >= 2]
    ordered = list(dict.fromkeys(content))
    if len(ordered) > MAX_TERMS:
        ordered = sorted(ordered, key=lambda w: (-len(w), w))[:MAX_TERMS]
    return ordered


def _implied_triggers(folded_query: str) -> list[tuple[str, tuple[str, ...]]]:
    """(phrase that fired, the words the library files that idea under) for this question."""

    fired: list[tuple[str, tuple[str, ...]]] = []
    for phrases, words in _IMPLIED_PHRASES:
        for phrase in phrases:
            if re.search(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])", folded_query):
                fired.append((phrase, words))
                break
    return fired


def rank_library(docs: list[LibraryDoc], query: str) -> Outcome:
    """Rank ``docs`` against a question. Pure: no database, no clock."""

    for doc in docs:
        if not doc.weights:
            doc.analyze()
    n = max(len(docs), 1)
    df: dict[str, int] = defaultdict(int)
    for doc in docs:
        for s in doc.weights:
            df[s] += 1
    vocabulary = list(df)
    by_first: dict[str, list[str]] = defaultdict(list)
    for s in vocabulary:
        by_first[s[:1]].append(s)

    def idf(s: str) -> float:
        return math.log(1.0 + n / df[s])

    display = _display_forms(docs)
    folded_query = " ".join(tokens(query))
    terms: list[_Term] = []
    corrected: list[tuple[str, str]] = []
    for word in _query_terms(query):
        term = _Term(word=word, stem=stem(word))
        s = term.stem
        if s in df:
            term.matches[s] = _Match(1.0, "exact")
        if len(s) >= 4:
            for v in vocabulary:
                if v != s and v.startswith(s) and len(v) - len(s) <= 6:
                    term.matches.setdefault(v, _Match(0.85, "prefix"))
        if s not in df and typo_allowance(s):
            limit = typo_allowance(s)
            pool = by_first.get(s[:1], []) if len(s) <= 5 else vocabulary
            for v in pool:
                if abs(len(v) - len(s)) <= limit and edit_distance(s, v, limit) <= limit:
                    term.matches.setdefault(v, _Match(0.7, "typo"))
        terms.append(term)

    # What the library files the same idea under: attached to the typed words that asked it,
    # so "never contact" is also found where the page says "suppress".
    related_words: list[str] = []
    for phrase, words in _implied_triggers(folded_query):
        said = {stem(t) for t in tokens(phrase)}
        targets = [t for t in terms if t.stem in said]
        if not targets:
            continue
        for word in words:
            for piece in tokens(word):
                s = stem(piece)
                if s not in df:
                    continue
                shown = display.get(s, piece)
                if shown not in related_words and s not in {t.stem for t in terms}:
                    related_words.append(shown)
                for target in targets:
                    target.matches.setdefault(s, _Match(0.55, "related"))

    for term in terms:
        found = [idf(v) for v in term.matches]
        # A word that names nothing in the library is weak evidence either way: it counts against
        # a page, but never as much as a rare word that the page does hold.
        term.idf = max(found) if found else min(math.log(1.0 + n), 2.0)
        for v, match in term.matches.items():
            if match.kind == "typo":
                corrected.append((term.word, display.get(v, v)))
                break

    total_idf = sum(t.idf for t in terms) or 1.0
    # A short question must be covered; a long, natural one only has to land on what it asks about.
    need = 0.5 if len(terms) <= 3 else max(0.25, 1.6 / len(terms))
    query_stems = {t.stem for t in terms}
    phrase = " ".join(t.word for t in terms)
    generic_type_titles = {v.casefold() for v in _TYPE_LABELS.values()}
    matched_vocab_stems = query_stems | {v for t in terms for v in t.matches}

    def _is_specific_entity_title(d: LibraryDoc) -> bool:
        if not (d.title_stems and set(d.title_stems) <= matched_vocab_stems):
            return False
        if d.folded_title in generic_type_titles:
            return False
        if len(d.title_stems) == 1 and (
            d.type_label.casefold() == "company description" or "self" in d.roles
        ):
            return False
        return True

    has_specific_title_hit = any(_is_specific_entity_title(d) for d in docs)
    ranked: list[Ranked] = []
    for doc in docs:
        raw = 0.0
        covered = 0.0
        kinds: list[str] = []
        hit_stems: set[str] = set()
        strong_hit = False
        for term in terms:
            best = 0.0
            best_kind = ""
            best_stem = ""
            for v, match in term.matches.items():
                weight = doc.weights.get(v)
                if weight and weight * match.weight > best:
                    best, best_kind, best_stem = weight * match.weight, match.kind, v
            if best:
                raw += term.idf * best
                covered += term.idf
                kinds.append(best_kind)
                hit_stems.add(best_stem)
                strong_hit = strong_hit or best_stem in doc.strong
        coverage = covered / total_idf if terms else 0.0
        title_match = bool(doc.title_stems and set(doc.title_stems) <= (query_stems | hit_stems))
        is_specific_title = _is_specific_entity_title(doc) and title_match
        if not (coverage >= need or (coverage >= need * 0.7 and strong_hit) or is_specific_title):
            continue
        score = raw * (0.35 + 0.65 * coverage)
        if doc.folded_title and phrase and phrase == doc.folded_title:
            score += 10.0
        elif doc.folded_title and phrase and phrase in doc.folded_title:
            score += 6.0
        if title_match:
            if is_specific_title and has_specific_title_hit and len(terms) > 1:
                score += 8.5
            elif has_specific_title_hit and not is_specific_title:
                score += 2.0
            else:
                score += 5.0
        weights_hit = {doc.weights.get(v, 0.0) for v in hit_stems}
        fields = [name for name, w in FIELD_WEIGHT.items() if w in weights_hit]
        if coverage >= 0.999 and all(k == "exact" for k in kinds):
            quality: Literal["exact", "close", "related"] = "exact"
        elif "related" not in kinds and coverage >= 0.5:
            quality = "close"
        else:
            quality = "related"
        ranked.append(
            Ranked(
                doc=doc,
                score=score,
                quality=quality,
                matched_fields=fields,
                matched_stems=hit_stems,
            )
        )
    ranked.sort(key=lambda r: (-r.score, r.doc.title.casefold(), r.doc.key))
    return Outcome(
        terms=terms,
        ranked=ranked,
        corrected=list(dict.fromkeys(corrected)),
        related=related_words,
        display=display,
    )


# --- Snippets --------------------------------------------------------------------------

SNIPPET_CHARS = 170


def _word_spans(text: str) -> list[tuple[int, int, list[str]]]:
    spans = []
    for match in _WORD.finditer(text):
        folded = _TOKEN.findall(fold(match.group()))
        if folded:
            spans.append((match.start(), match.end(), [stem(t) for t in folded]))
    return spans


def snippet_for(ranked: Ranked) -> tuple[str | None, list[list[int]]]:
    """The sentence of the page that holds the most matched words, with the words marked."""

    doc = ranked.doc
    wanted = ranked.matched_stems
    best: tuple[int, str] | None = None
    for source in (*doc.claims, doc.body):
        plain = plain_wikitext(source).strip()
        if not plain:
            continue
        for sentence in _SENTENCE.split(plain):
            sentence = sentence.strip(" -*\t")
            if not sentence:
                continue
            seen = {s for _a, _b, stems in _word_spans(sentence) for s in stems if s in wanted}
            if seen and (best is None or len(seen) > best[0]):
                best = (len(seen), sentence)
    if best is None:
        # The page matched on its title, an alias or its owner: lead with its own first words.
        lead = ""
        for source in (doc.claims[0] if doc.claims else "", doc.body):
            plain = plain_wikitext(source).strip()
            if plain:
                lead = _SENTENCE.split(plain)[0].strip(" -*\t")
                break
        if not lead:
            return None, []
        best = (0, lead)
    text = best[1]
    spans = [(a, b) for a, b, stems in _word_spans(text) if any(s in wanted for s in stems)]
    if len(text) > SNIPPET_CHARS:
        first = spans[0][0] if spans else 0
        start = max(0, first - 50)
        if start:
            space = text.find(" ", start)
            start = space + 1 if 0 <= space < first else start
        end = min(len(text), start + SNIPPET_CHARS)
        if end < len(text):
            space = text.rfind(" ", start, end)
            end = space if space > start else end
        prefix = "\u2026" if start else ""
        suffix = "\u2026" if end < len(text) else ""
        shift = start - len(prefix)
        window = prefix + text[start:end].rstrip() + suffix
        spans = [(a - shift, b - shift) for a, b in spans if a >= start and b <= end]
        text = window
    return text, [[a, b] for a, b in spans if 0 <= a < b <= len(text)]


# --- The documents a search ranks ------------------------------------------------------

#: The label a reader sees for a page type. It is the one declaration in
#: ``models.BRAIN_PAGE_TYPES``; a local copy drifted, which is why an ``icp`` page used
#: to render as "Icp" in the library while the Brain calls it "ICP".
_TYPE_LABELS = dict(BRAIN_PAGE_TYPES)


def _type_label(raw: str, roles: tuple[str, ...] = ()) -> str:
    if "competitor" in roles:
        return "Competitor"
    key = str(raw or "").strip().lower()
    return _TYPE_LABELS.get(key) or key.replace("_", " ").replace("-", " ").capitalize() or "Page"


_KIND_BY_AUTHORITY: dict[str, str] = {
    "entity": "entity",
    "article": "article",
    "playbook": "playbook",
    "motion_brief": "motion_brief",
}


def _native_doc(
    entry: wire.CatalogEntry,
    page,
    *,
    source=None,
    claims: tuple[str, ...] = (),
) -> LibraryDoc:
    """One verified native page as the ranker's document.

    A source-backed page keeps the shape it always had in Aria's read: the source's title and
    claim text, an empty body, and no native claims. Every other native page carries its body,
    aliases, accepted roles and accepted claims, so ranking and snippets read exactly what they
    read before.
    """

    roles = tuple(accepted_roles(page.roles) or ())
    if source is not None:
        return LibraryDoc(
            key=f"{BRAIN_KEY_PREFIX}{page.id}",
            title=source.title,
            kind="native",
            type_label=_type_label(page.page_type, roles),
            claims=(source.claim.text,),
            owner=_owner_label(page),
            recorded_at=source.as_of,
            page=page,
            source=source,
        )
    return LibraryDoc(
        key=f"{BRAIN_KEY_PREFIX}{page.id}",
        title=page.title,
        kind="native",
        type_label=_type_label(page.page_type, roles),
        aliases=tuple(_page_aliases(page.facets)),
        roles=roles,
        body=page.body or "",
        claims=tuple(claims),
        owner=_owner_label(page),
        recorded_at=page.as_of,
        page=page,
    )


def _catalog_doc(entry: wire.CatalogEntry, kind: str) -> LibraryDoc:
    """One verified non-native page: its title and type label, as the corpus always had it."""

    return LibraryDoc(
        key=entry.page_key,
        title=entry.title,
        kind=kind,  # type: ignore[arg-type]
        type_label=_type_label(entry.classification.type),
        recorded_at=entry.as_of,
    )


def _docs_from_verified(
    context: KnowledgeRequestContext,
    verified: list[tuple[object, object, wire.CatalogEntry]],
    *,
    include_source_backed: bool,
) -> list[LibraryDoc]:
    """Documents for the verified candidates, reading page rows and claims in one bounded pass."""

    from .library_candidates import alias_views, claim_texts, page_rows

    native = [
        (candidate, page, entry)
        for candidate, page, entry in verified
        if getattr(candidate, "authority", "") == "native"
    ]
    # The candidate carries the native page id; a verified page's ``root_id`` names the
    # identity it verified (for a source-backed page that is its canonical entity, not the
    # native row this read shows).
    rows = page_rows(
        context, [candidate.page_id for candidate, _page, _entry in native if candidate.page_id]
    )
    source_ids, source_views = alias_views(context, list(rows.values()))
    claims = claim_texts(context, [page_id for page_id in rows if page_id not in source_ids])
    docs: list[LibraryDoc] = []
    for candidate, page, entry in verified:
        if getattr(candidate, "authority", "") != "native":
            docs.append(_catalog_doc(entry, _KIND_BY_AUTHORITY[candidate.authority]))
            continue
        row = rows.get(candidate.page_id)
        if row is None:
            continue
        if getattr(page, "alias_from", None) is not None:
            # A source-backed page is represented by its canonical entity in the library
            # population (the entity authority proposed that page on its own), but Aria's read
            # has always shown the page itself with its source title.
            if not include_source_backed:
                continue
            source = source_views.get(row.id)
            if source is None:
                continue
            docs.append(_native_doc(entry, row, source=source))
            continue
        if not _native_page_available(context, row):
            continue
        docs.append(_native_doc(entry, row, claims=tuple(claims.get(row.id, ()))))
    return docs


# --- The reads -------------------------------------------------------------------------


def search_native_rows(
    context: KnowledgeRequestContext, *, query: str, limit: int = 10
) -> list[dict[str, object]]:
    """Accepted native pages best matching ``query``, as the rows the Aria read is built from.

    The same candidate retrieval and ranking the library search box uses, so a question put to
    Aria and a word typed into the library find the same pages. Only pages the actor may read
    are in the corpus, and a source-backed page keeps the source view this read has always
    served.
    """

    needle = str(query or "").strip()
    if not needle or len(needle) > MAX_QUERY_CHARS:
        return []
    _validate_context(context, write=False)
    from .library_candidates import (
        SEARCH_REQUEST_SECONDS,
        VERIFY_MAX_PAGES,
        budget_for,
        collect,
        verify,
    )

    # One request-scoped memo per search, exactly as the metadata read does: verifying many
    # pages re-derives the same eligibility and metadata querysets, and every catalog read that
    # joins them shares one build per request instead of one per page.
    context = enable_request_memo(replace(context))
    # The catalog's bound leg, not a bare bind: a source-backed page verifies through its
    # canonical entity, which joins the identity-key table, so this read must run the same
    # identity-key self-heal every catalog read runs. It is the same leg the library box uses.
    with read_leg(context):
        # Both clocks start after the cold read leg: its self-heal and unavailable-ids statements
        # cost seconds on a cold database, and a clock started before them would spend the whole
        # allowance on them and skip every page (an empty answer that claims to be complete).
        started = time.monotonic()
        deadline = started + SEARCH_REQUEST_SECONDS
        selected = collect(context, needle, include_source_backed=True, deadline=deadline)
        outcome = verify(
            context,
            selected.candidates,
            budget=budget_for(started),
            opening=None,
            limit=max(1, limit),
            max_pages=max(VERIFY_MAX_PAGES, min(max(1, limit), 6)),
            deadline=deadline,
        )
        if not (selected.probed and outcome.complete):
            logger.warning(
                "library search native read degraded organization=%s request=%s complete=%s unread=%d",
                context.organization_id,
                context.request_id,
                outcome.complete,
                outcome.unread,
            )
        docs = _docs_from_verified(context, outcome.verified, include_source_backed=True)
    ranked = rank_library(docs, needle)
    # Visibility is enforced here too: this is the fallback leg of the Brain's
    # search read, so a page the actor may not see must not reach an answer just
    # because the phrase leg found nothing (D50 clause 4).
    from .brain_reads import _visibility_scope
    from .brain_visibility import page_is_visible

    reader, organization = _visibility_scope(context)
    rows: list[dict[str, object]] = []
    for ranked_item in ranked.ranked[: max(1, limit)]:
        page = ranked_item.doc.page
        if page is None:
            continue
        if organization is None or not page_is_visible(
            page, reader, organization=organization
        )[0]:
            continue
        rows.append(_page_row(page, ranked_item.doc.source))
    return rows


def search_library(
    context: KnowledgeRequestContext,
    *,
    query: str,
    limit: int = DEFAULT_LIMIT,
    identity_format: IdentityFormat | None = None,
) -> LibrarySearch:
    needle = str(query or "").strip()
    if not needle:
        raise KnowledgeServiceError("query must contain a non-whitespace value")
    if len(needle) > MAX_QUERY_CHARS:
        raise KnowledgeServiceError(f"query exceeds the {MAX_QUERY_CHARS}-character limit")
    if not 1 <= limit <= MAX_LIMIT:
        raise KnowledgeServiceError(f"limit must be between 1 and {MAX_LIMIT}")
    started = time.monotonic()
    from .library_candidates import (
        SEARCH_REQUEST_SECONDS,
        budget_for,
        collect,
        coverage,
        opening_fingerprint,
        verify,
    )

    context = enable_request_memo(replace(context))

    # The catalog's bound read leg and identity scope: the same live organization bind, the same
    # identity-key self-heal and the same reference-mode keys every other catalog read uses.
    alias = current_tenant_db_alias()
    with read_leg(context), identity_scope(context, identity_format):
        opening = opening_fingerprint(context)
        counts = coverage(context, fingerprint=opening, alias=alias)
        # The search clock starts here, not at the request start: the cold read leg (a 3.4 s
        # unavailable-ids statement measured on a cold database) and the bounded count attempt are
        # paid first, so a first-ever search still has its whole allowance for the legs that answer
        # it. The request start stays above for ``elapsed_ms``, which reports the whole read.
        search_started = time.monotonic()
        deadline = search_started + SEARCH_REQUEST_SECONDS
        selected = collect(context, needle, include_source_backed=False, deadline=deadline)
        outcome = verify(
            context,
            selected.candidates,
            budget=budget_for(search_started),
            opening=opening,
            limit=limit,
            deadline=deadline,
        )
        if not (selected.complete and outcome.complete):
            logger.warning(
                "library search degraded organization=%s request=%s complete=%s unread=%d",
                context.organization_id,
                context.request_id,
                outcome.complete,
                outcome.unread,
            )
        docs = _docs_from_verified(context, outcome.verified, include_source_backed=False)
    ranked = rank_library(docs, needle)
    results: list[LibraryHit] = []
    for ranked_item in ranked.ranked[:limit]:
        snippet, highlights = snippet_for(ranked_item)
        doc = ranked_item.doc
        results.append(
            LibraryHit(
                page_key=doc.key,
                title=plain_wikitext(doc.title).strip() or "Untitled",
                kind=doc.kind,
                type_label=doc.type_label,
                quality=ranked_item.quality,
                matched=ranked_item.matched_fields or ["title"],
                snippet=snippet,
                highlights=highlights,
                owner=doc.owner or None,
                recorded_at=doc.recorded_at.date().isoformat() if doc.recorded_at else None,
            )
        )
    return LibrarySearch(
        query=needle,
        reading=LibrarySearchReading(
            terms=[t.word for t in ranked.terms] or [needle.casefold()],
            corrected=[[typed, read] for typed, read in ranked.corrected],
            related=ranked.related,
        ),
        results=results,
        # Pages the indexes proposed, not the verified few: the list is the top verified results
        # of that matched set, and `complete` says the read was bounded.
        total_matches=selected.matched,
        searched=LibrarySearchCoverage(
            native_pages=counts.native_pages,
            entity_pages=counts.entity_pages,
            entity_pages_unread=outcome.unread,
            complete=selected.complete and outcome.complete and outcome.unread == 0,
            other_pages=counts.other_pages,
            coverage="known" if counts.known else "unknown",
            revision=opening,
        ),
        elapsed_ms=int((time.monotonic() - started) * 1000),
    )
