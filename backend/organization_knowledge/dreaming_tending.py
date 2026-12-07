"""Brain tending: what nightly dreaming does to the Company Brain itself.

The platform observations in :mod:`dreaming` notice patterns in other surfaces. Tending
looks at the Brain's own accepted pages and does the three jobs the product promises:

* **Link** a page nobody can reach (no link to or from any other page) to the pages it
  is most about, found by the words they share, weighted so a rare shared word counts more.
* **Flag** two statements that give different numbers for the same thing, and mark the older
  one as possibly out of date when the other is clearly newer. Both are only flagged. Nothing
  is retired or rewritten.
* **Reword for retrieval**: a registered phrasing provider (a model, in production) gives a
  few other ways a person might ask about a page, so a question in other words still finds it.

Every change is a PROPOSAL: one proposed edit per page that adds a clearly labelled
``## Dreaming notes`` section to the page body. Nothing is read from it until a person
accepts the edit in the review queue. A page that already has an open dreaming edit waits for
that edit's decision, a dismissed identical edit is never proposed again, and a repeat night
with nothing new writes nothing. The planner below is deterministic and does not call a model;
only :func:`tend_brain` asks the phrasing provider, and only for the bounded set of pages that
need it.

After a person accepts a link edit the page body holds a ``[[Title]]`` link. Links follow
accepted text: :func:`reconcile_links` (the first step of every night) writes the link rows
for accepted bodies that name a page the graph does not yet link to. It derives structure from
text a person already accepted; it never accepts anything.

WHICH PAGES A NIGHT MAY DERIVE FROM

Tending runs as a system principal, and a system principal resolves no team, no
visibility role and no private author, so the audience it may read is exactly the
``org`` audience. :func:`load_snapshot` therefore loads only accepted pages that
``brain_audience.org_audience_page_ids`` admits: a level and target
``brain_visibility.page_is_visible`` resolves for an unresolved reader, and -- for a
source-backed page -- a projection that is still current, eligible and needs no access
grant. A ``team``,
``role`` or ``private`` page, and a page whose level does not resolve, is not in
the pool at all: its title, its body and its claims can never become a link note,
a quoted conflict, or an insight on a broader page. Proposed claims are read only
from the eligible pages too, because a pending draft is not knowledge and quoting
it into an accepted page would publish unreviewed material. The link graph is
counted over eligible endpoints for the same reason, so a link from a restricted
page cannot mask a public page as "already reachable".
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from django.db import transaction

from tenancy.connection_manager import current_tenant_db_alias

from .brain_audience import org_audience_page_ids
from .brain_links import sync_page_links
from .brain_reads import _SEARCH_STOPWORDS, _SEARCH_WORD
from .brain_review import BrainReviewConflict, propose_page, propose_page_edit
from .dreaming_providers import (
    PagePhraser,
    PhrasingRequest,
    PhrasingUnavailableError,
    get_page_phraser,
)
from .models import (
    BrainClaim,
    BrainLink,
    BrainPage,
    BrainPageEdit,
    BrainPageRevision,
    BrainReviewDecision,
)
from .services import KnowledgeRequestContext, _bind_database_scope
from .wiki_articles import parse_wiki_links

NOTES_HEADING = "## Dreaming notes"
DREAMING_ACTOR_PREFIX = "system:organization-knowledge-dreaming"
TENDING_AUTO_APPLY_FLAG = "knowledge_tending_auto_apply_enabled"
AUTO_APPLICABLE_KINDS = frozenset({"link", "phrasing"})
#: The only visibility level an unresolved system reader may derive from. Kept as a
#: literal so the page query can filter in SQL before the read is bounded; the
#: decision itself is still taken by ``org_audience_page_ids`` below.
ORG_AUDIENCE_VISIBILITY = "org"


def tending_auto_apply_enabled(organization_id: Any, *, using: str | None = None) -> bool:
    """Return True only when the organization explicitly turned on tending auto-apply."""
    from users.models import Organization

    alias = using or current_tenant_db_alias()
    org = Organization.objects.using(alias).filter(id=organization_id).first()
    if org is None or not isinstance(org.settings, Mapping):
        return False
    return org.settings.get(TENDING_AUTO_APPLY_FLAG) is True

#: Bounds. Each is a module constant with a test, so a night cannot grow without a code change.
MAX_PAGES_READ = 600
MIN_SHARED_TERMS = 2
MAX_LINKS_PER_PAGE = 2
LINK_RELATIVE_FLOOR = 0.6
CONFLICT_MIN_SHARED_TERMS = 2
CONFLICT_MIN_OVERLAP = 0.5
STALE_GAP_DAYS = 30
MAX_PHRASED_PAGES = 12
#: Dreaming never buries a reviewer: with this many of its edits already waiting, it adds none.
MAX_WAITING_EDITS = 12
PHRASE_BATCH = 6
MAX_PHRASES_PER_PAGE = 4
MAX_PHRASE_CHARS = 80
MAX_NOTE_TEXT = 220

_NUMBER_UNIT = re.compile(
    r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)\s*(?:(?:business|working|calendar)\s+)?(%|[a-z]{3,})",
    re.IGNORECASE,
)
_UNIT_SKIP = frozenset({"and", "the", "for", "per", "was", "were", "from", "with", "that"})


@dataclass(frozen=True, slots=True)
class PageView:
    """One accepted page as tending reads it."""

    id: str
    slug: str
    title: str
    page_type: str
    body: str
    native: bool
    claims: tuple["ClaimView", ...] = ()


@dataclass(frozen=True, slots=True)
class ClaimView:
    page_slug: str
    page_title: str
    text: str
    observed_at: datetime
    status: str
    source_ref: str = ""


@dataclass(frozen=True, slots=True)
class Change:
    """One thing tending proposes, in words a person can read."""

    kind: str  # link | phrasing | conflict | stale
    page_slug: str
    note_label: str  # Related | Also asked as | Check
    note: str
    why: str
    related_slugs: tuple[str, ...] = ()
    key: str = ""


@dataclass(slots=True)
class Snapshot:
    pages: list[PageView]
    proposed_claims: list[ClaimView]
    linked_page_ids: set[str]
    link_count: int
    as_of: datetime
    waiting_page_ids: set[str] = field(default_factory=set)
    phrasing_checked_page_ids: set[str] = field(default_factory=set)
    organization_id: str | None = None

    @property
    def orphans(self) -> list[PageView]:
        return [p for p in self.pages if p.id not in self.linked_page_ids]


def _stem(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def _terms(text: str) -> set[str]:
    found: set[str] = set()
    for word in _SEARCH_WORD.findall(str(text or "").casefold()):
        word = word.strip("'-")
        if len(word) < 3 or word in _SEARCH_STOPWORDS or word.isdigit():
            continue
        found.add(_stem(word))
    return found


def _page_text(page: PageView) -> str:
    main = split_notes(page.body)[0]
    return " ".join([page.title, main, *(c.text for c in page.claims)])


def split_notes(body: str) -> tuple[str, list[str]]:
    """The body without its dreaming section, and that section's note lines."""

    text = str(body or "")
    index = text.find(NOTES_HEADING)
    if index < 0:
        return text.rstrip(), []
    rest = text[index + len(NOTES_HEADING) :]
    following = re.search(r"\n## ", rest)
    section = rest[: following.start()] if following else rest
    tail = rest[following.start() :] if following else ""
    lines = [line[2:].strip() for line in section.splitlines() if line.startswith("- ")]
    return (text[:index].rstrip() + tail.rstrip()).rstrip(), lines


def merge_notes(body: str, additions: Mapping[str, Sequence[str]]) -> str:
    """The body with its dreaming section extended by ``additions``. Idempotent."""

    main, existing = split_notes(body)
    grouped: dict[str, list[str]] = {"Related": [], "Also asked as": [], "Check": []}
    for line in existing:
        label, _, rest = line.partition(":")
        if label in grouped and rest.strip():
            grouped[label].extend(item.strip() for item in rest.split("|") if item.strip())
    for label, items in additions.items():
        for item in items:
            if item.strip() and item.strip() not in grouped[label]:
                grouped[label].append(item.strip())
    lines = [f"- {label}: {' | '.join(items)}" for label, items in grouped.items() if items]
    if not lines:
        return main
    return f"{main}\n\n{NOTES_HEADING}\n" + "\n".join(lines) + "\n"


def load_snapshot(organization_id: Any, *, as_of: datetime) -> Snapshot:
    """Accepted org-audience pages, their claims and the link graph.

    Call inside the tenant scope binding. Only pages a system principal may read are
    loaded (see the module docstring), so every planner below derives from the
    ``org`` audience and nothing else.
    """
    from django.db.models import Case, IntegerField, Value, When

    from users.models import Organization

    alias = current_tenant_db_alias()
    organization = Organization.objects.using(alias).filter(id=organization_id).first()
    if organization is None:
        return Snapshot(
            pages=[],
            proposed_claims=[],
            linked_page_ids=set(),
            link_count=0,
            as_of=as_of,
            organization_id=str(organization_id),
        )
    pages_qs = (
        BrainPage.all_objects.using(alias)
        .filter(
            organization_id=organization_id,
            status=BrainPage.Status.ACCEPTED,
            visibility=ORG_AUDIENCE_VISIBILITY,
        )
        .exclude(slug__startswith="integration-outcome-")
        .annotate(
            _is_machine_outcome=Case(
                When(source_projection_id__isnull=False, then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            )
        )
        .order_by("_is_machine_outcome", "slug")[:MAX_PAGES_READ]
    )
    # The SQL filter is an index-friendly pre-filter; the shared audience check still
    # decides, and it also applies the source gate a bare visibility read cannot.
    candidates = list(pages_qs)
    audience = org_audience_page_ids(
        candidates,
        organization_id=organization_id,
        using=alias,
        as_of=as_of,
        organization=organization,
    )
    rows = [row for row in candidates if row.id in audience]
    ids = [row.id for row in rows]
    claims_by_page: dict[Any, list[ClaimView]] = defaultdict(list)
    proposed: list[ClaimView] = []
    titles = {row.id: (row.slug, row.title) for row in rows}
    claim_rows = (
        BrainClaim.all_objects.using(alias)
        .filter(organization_id=organization_id)
        .select_related("page")
        .order_by("observed_at", "id")
    )
    for claim in claim_rows:
        view = ClaimView(
            page_slug=claim.page.slug,
            page_title=claim.page.title,
            text=claim.text,
            observed_at=claim.observed_at,
            status=claim.status,
            source_ref=claim.source_ref,
        )
        if claim.status == BrainClaim.Status.ACCEPTED and claim.page_id in titles:
            claims_by_page[claim.page_id].append(view)
        elif claim.status == BrainClaim.Status.PROPOSED and claim.page_id in titles:
            # A pending claim is only a second opinion on a page that is already
            # readable knowledge. One attached to a draft or to a restricted page
            # is not evidence an org-wide night may quote.
            proposed.append(view)
    eligible_ids = {row.id for row in rows}
    linked: set[str] = set()
    link_count = 0
    for source_id, target_id in BrainLink.all_objects.using(alias).filter(
        organization_id=organization_id
    ).values_list("source_page_id", "target_page_id"):
        if source_id not in eligible_ids or target_id not in eligible_ids:
            continue
        linked.add(str(source_id))
        linked.add(str(target_id))
        link_count += 1
    waiting_rows = list(
        BrainPageEdit.all_objects.using(alias)
        .filter(
            organization_id=organization_id,
            status=BrainPageEdit.Status.PROPOSED,
            proposed_by__startswith=DREAMING_ACTOR_PREFIX,
            page_id__in=eligible_ids,
        )
        .values_list("page_id", "created_at")
    )
    waiting = {str(page_id) for page_id, _created_at in waiting_rows}
    phrasing_checked: set[str] = set()
    if waiting_rows:
        latest_waiting_at = max(created_at for _page_id, created_at in waiting_rows)
        for row in rows:
            if row.updated_at <= latest_waiting_at:
                phrasing_checked.add(str(row.id))
    pages = [
        PageView(
            id=str(row.id),
            slug=row.slug,
            title=row.title,
            page_type=row.page_type,
            body=row.body,
            native=row.source_projection_id is None,
            claims=tuple(claims_by_page.get(row.id, ())),
        )
        for row in rows
        if row.id in set(ids)
    ]
    return Snapshot(
        pages=pages,
        proposed_claims=proposed,
        linked_page_ids=linked,
        link_count=link_count,
        as_of=as_of,
        waiting_page_ids=waiting,
        phrasing_checked_page_ids=phrasing_checked,
        organization_id=str(organization_id),
    )


# ---------------------------------------------------------------------------- planners


def plan_links(snapshot: Snapshot) -> list[Change]:
    """Link each unreachable native page to the pages it is most about."""

    pages = snapshot.pages
    documents = {page.slug: _terms(_page_text(page)) for page in pages}
    title_terms = {page.slug: _terms(page.title) for page in pages}
    frequency: dict[str, int] = defaultdict(int)
    for terms in documents.values():
        for term in terms:
            frequency[term] += 1
    total = max(1, len(pages))
    title_count: dict[str, int] = defaultdict(int)
    for page in pages:
        title_count[page.title.strip().casefold()] += 1
    changes: list[Change] = []
    for orphan in snapshot.orphans:
        if not orphan.native or orphan.page_type == "index":
            continue
        already = {
            link.target_title.casefold()
            for link in parse_wiki_links(orphan.body, self_slug=orphan.slug)
        }
        scored: list[tuple[float, PageView, list[str]]] = []
        for other in pages:
            if other.slug == orphan.slug or title_count[other.title.strip().casefold()] != 1:
                continue
            if other.title.casefold() in already:
                continue
            shared = documents[orphan.slug] & documents[other.slug]
            if len(shared) < MIN_SHARED_TERMS:
                continue
            score = 0.0
            for term in shared:
                weight = math.log(1 + total / frequency[term])
                if term in title_terms[other.slug] or term in title_terms[orphan.slug]:
                    weight *= 2
                score += weight
            scored.append((score, other, sorted(shared, key=lambda t: (-frequency[t], t))))
        if not scored:
            continue
        scored.sort(key=lambda item: (-item[0], item[1].slug))
        best = scored[0][0]
        for score, other, shared in scored[:MAX_LINKS_PER_PAGE]:
            if score < best * LINK_RELATIVE_FLOOR:
                continue
            words = ", ".join(sorted(shared, key=lambda t: (frequency[t], t))[:3])
            changes.append(
                Change(
                    kind="link",
                    page_slug=orphan.slug,
                    note_label="Related",
                    note=f"[[{other.title}]]",
                    why=(
                        f"“{orphan.title}” had no link to or from any other page, so nobody "
                        f"could reach it from the rest of the Brain. It shares {words} with "
                        f"“{other.title}”, so it is linked there."
                    ),
                    related_slugs=(other.slug,),
                    key=f"link:{orphan.slug}:{other.slug}",
                )
            )
    return changes


def _numbers(text: str) -> dict[str, set[str]]:
    """Each unit word or percent sign mapped to the numbers written with it."""

    found: dict[str, set[str]] = defaultdict(set)
    for number, unit in _NUMBER_UNIT.findall(text):
        unit = unit.casefold()
        if unit in _UNIT_SKIP:
            continue
        found[_stem(unit)].add(number.replace(",", ""))
    return found


def _quote(text: str) -> str:
    clean = " ".join(str(text).split())
    return clean if len(clean) <= MAX_NOTE_TEXT else clean[: MAX_NOTE_TEXT - 1].rstrip() + "…"


def plan_conflicts(snapshot: Snapshot) -> list[Change]:
    """Two statements on the same thing that give different numbers; flag, never resolve."""

    claims = [claim for page in snapshot.pages for claim in page.claims]
    claims.extend(snapshot.proposed_claims)
    prepared = [(claim, _terms(claim.text), _numbers(claim.text)) for claim in claims]
    editable = {page.slug for page in snapshot.pages if page.native}
    changes: list[Change] = []
    seen: set[tuple[str, str]] = set()
    for i, (left, left_terms, left_numbers) in enumerate(prepared):
        for right, right_terms, right_numbers in prepared[i + 1 :]:
            if left.page_slug == right.page_slug and left.text == right.text:
                continue
            units = [
                unit
                for unit in set(left_numbers) & set(right_numbers)
                if left_numbers[unit].isdisjoint(right_numbers[unit])
            ]
            if not units:
                continue
            shared = left_terms & right_terms
            smaller = min(len(left_terms), len(right_terms)) or 1
            if len(shared) < CONFLICT_MIN_SHARED_TERMS or len(shared) / smaller < CONFLICT_MIN_OVERLAP:
                continue
            pair = tuple(sorted((f"{left.page_slug}:{left.text}", f"{right.page_slug}:{right.text}")))
            if pair in seen:
                continue
            seen.add(pair)
            older, newer = (left, right) if left.observed_at <= right.observed_at else (right, left)
            gap = newer.observed_at - older.observed_at
            for mine, other in ((left, right), (right, left)):
                if mine.page_slug not in editable or mine.status != BrainClaim.Status.ACCEPTED:
                    continue
                other_state = " (not yet accepted)" if other.status != BrainClaim.Status.ACCEPTED else ""
                if mine is older and gap >= timedelta(days=STALE_GAP_DAYS) and (
                    other.status == BrainClaim.Status.ACCEPTED
                ):
                    kind, label = "stale", "Check"
                    note = (
                        f"May be out of date: this page says “{_quote(mine.text)}” "
                        f"({mine.observed_at.date()}), but “{other.page_title}” says "
                        f"“{_quote(other.text)}” ({other.observed_at.date()})."
                    )
                    why = (
                        f"“{mine.page_title}” says “{_quote(mine.text)}” and was last confirmed "
                        f"on {mine.observed_at.date()}. “{other.page_title}” gives a different "
                        f"figure on {other.observed_at.date()}, so the older one is marked as "
                        "possibly out of date."
                    )
                else:
                    kind, label = "conflict", "Check"
                    note = (
                        f"Two answers: this page says “{_quote(mine.text)}” but "
                        f"“{other.page_title}” says “{_quote(other.text)}”{other_state}. "
                        "Confirm which is right."
                    )
                    both = other.status == BrainClaim.Status.ACCEPTED
                    why = (
                        f"“{mine.page_title}” says “{_quote(mine.text)}” while “{other.page_title}” "
                        f"says “{_quote(other.text)}”{other_state}. They give different figures "
                        "for the same thing. "
                        + (
                            "Both pages are flagged until someone confirms which is right."
                            if both
                            else f"“{mine.page_title}” is flagged so nobody answers from one "
                            "figure without knowing about the other."
                        )
                    )
                digest = hashlib.sha256(f"{kind}|{mine.text}|{other.text}".encode()).hexdigest()[:10]
                changes.append(
                    Change(
                        kind=kind,
                        page_slug=mine.page_slug,
                        note_label=label,
                        note=note,
                        why=why,
                        related_slugs=(other.page_slug,),
                        key=f"{kind}:{mine.page_slug}:{digest}",
                    )
                )
    return changes


_INSIGHT_THEMES: dict[str, tuple[str, tuple[str, ...]]] = {
    "pricing": (
        "Outcome cites pricing, cost, budget constraints, or commercial value objections.",
        ("pricing", "price", "cost", "expensive", "budget"),
    ),
    "integration": (
        "Outcome cites CRM, API, data sync, or third-party integration requirements or friction.",
        ("integration", "integrate", "api", "sync", "webhook", "crm"),
    ),
    "onboarding": (
        "Outcome cites setup, implementation, migration, or time-to-value rollout factors.",
        ("onboarding", "setup", "implementation", "migration", "rollout"),
    ),
    "competitor-pain": (
        "Outcome cites switching from, replacing, or comparing against a named competitor or incumbent.",
        ("competitor", "switching from", "replacing", "alternative", "incumbent"),
    ),
    "workflow-friction": (
        "Outcome cites manual process pain, operational bottlenecks, slow workflows, or workarounds.",
        ("manual", "bottleneck", "slow", "friction", "workaround"),
    ),
}
_INSIGHT_JEV_MIN_CONFIDENCE = 0.55
_INSIGHT_OUTCOME_EXCERPT_CHARS = 360


def _classify_outcomes_with_jev(
    outcomes: Sequence[PageView],
    *,
    organization_id: str,
    client: Any = None,
) -> dict[str, list[PageView]] | None:
    """Batch-classify outcome pages into generic B2B GTM themes using Jev ChoiceQuestion."""

    from .judgment import CLIENT, ChoiceAnswer, ChoiceQuestion, MAX_QUESTIONS_PER_REQUEST

    active_client = client or CLIENT
    criteria = {theme: desc for theme, (desc, _kws) in _INSIGHT_THEMES.items()}
    criteria["other"] = "Outcome does not clearly match any listed GTM theme."
    grouped: dict[str, list[PageView]] = defaultdict(list)
    any_judged = False
    for start in range(0, len(outcomes), MAX_QUESTIONS_PER_REQUEST):
        batch = outcomes[start : start + MAX_QUESTIONS_PER_REQUEST]
        state = {
            "job": "dreaming_outcome_theme_classification",
            "outcomes": [
                {
                    "id": f"o{idx}",
                    "title": str(page.title or "")[:120],
                    "excerpt": " ".join(_page_text(page).split())[:_INSIGHT_OUTCOME_EXCERPT_CHARS],
                }
                for idx, page in enumerate(batch)
            ],
        }
        questions = {
            f"o{idx}": ChoiceQuestion(
                instructions=(
                    f"Classify outcome o{idx} in state['outcomes'] into the single primary GTM theme "
                    "evidenced by its title and excerpt, or 'other' when none clearly fits."
                ),
                criteria=criteria,
            )
            for idx in range(len(batch))
        }
        decision = active_client.decide_with_status(
            organization_id=organization_id,
            state=state,
            questions=questions,
        )
        if not decision.ok or decision.response is None:
            return None
        any_judged = True
        for idx, page in enumerate(batch):
            ans = decision.response.answers.get(f"o{idx}")
            if not isinstance(ans, ChoiceAnswer):
                continue
            choice = str(ans.choice or "").strip()
            conf = float(getattr(ans, "confidence", 0.0) or 0.0)
            if choice in _INSIGHT_THEMES and conf >= _INSIGHT_JEV_MIN_CONFIDENCE:
                grouped[choice].append(page)
    return grouped if any_judged else None


def plan_insights(
    snapshot: Snapshot,
    *,
    organization_id: Any = None,
    client: Any = None,
) -> list[Change]:
    """Observe patterns in outcomes and draft Learned pages with evidence blocks.

    The learning loop: outcomes accumulate -> patterns emerge -> curator drafts
    Learned pages (sequence-pattern) with evidence. Uses Jev ``ChoiceQuestion``
    when available and falls back deterministically to generic B2B themes when
    Jev is offline or unconfigured.
    """
    changes: list[Change] = []
    outcomes = [p for p in snapshot.pages if p.page_type == "outcome"]
    if len(outcomes) < 3:
        return changes

    org_id = str(organization_id or snapshot.organization_id or "").strip()
    by_theme: dict[str, list[PageView]] | None = None
    if org_id:
        try:
            by_theme = _classify_outcomes_with_jev(
                outcomes, organization_id=org_id, client=client
            )
        except Exception:
            by_theme = None

    if by_theme is None:
        by_theme = {}
        for theme, (_desc, keywords) in _INSIGHT_THEMES.items():
            by_theme[theme] = [
                p for p in outcomes if any(kw in _page_text(p).lower() for kw in keywords)
            ]

    existing_slugs = {p.slug for p in snapshot.pages}
    observed_day = snapshot.as_of.date().isoformat()
    for theme in _INSIGHT_THEMES:
        matches = by_theme.get(theme) or []
        if len(matches) < 3:
            continue

        pattern_slug = f"pattern-{theme}"
        if pattern_slug in existing_slugs:
            continue

        sample_size = len(matches)
        outcome_names = [p.title for p in matches[:5]]
        note = (
            f"Draft a sequence-pattern page for '{theme}' from {sample_size} outcomes "
            f"({', '.join(outcome_names)}; observed {observed_day})"
        )
        changes.append(
            Change(
                kind="insight",
                page_slug=pattern_slug,
                note_label="Pattern",
                note=note[:MAX_NOTE_TEXT],
                why=f"Learning loop: {sample_size} outcomes share the '{theme}' pattern",
                related_slugs=tuple(p.slug for p in matches[:5]),
                key=f"insight:{pattern_slug}:{sample_size}",
            )
        )

    return changes


def _figures(text: str) -> set[str]:
    """The numbers written in ``text`` ("4", "2.5", "1,000" -> "1000"), as comparable strings."""

    return {match.replace(",", "") for match in re.findall(r"\d+(?:[.,]\d+)*", text)}


def clean_phrases(page: PageView, raw: Sequence[object]) -> list[str]:
    """Keep short, new, plain phrases. A model's output is never trusted as it comes."""

    existing = _page_text(page).casefold()
    kept: list[str] = []
    for item in raw:
        phrase = " ".join(str(item).split()).strip(" .?!\"'")
        folded = phrase.casefold()
        if not phrase or len(phrase) > MAX_PHRASE_CHARS or "|" in phrase or "[[" in phrase:
            continue
        if "\n" in str(item) or _figures(phrase) - _figures(existing):
            # A figure the page does not carry ("within 9 hours" on a page that says 4) would teach
            # retrieval a claim the page never made.
            continue
        if folded in existing or folded in (k.casefold() for k in kept):
            continue
        kept.append(phrase)
        if len(kept) == MAX_PHRASES_PER_PAGE:
            break
    return kept


def pages_needing_phrasing(snapshot: Snapshot) -> list[PageView]:
    """Native accepted pages with no phrasing yet; unreachable pages first, then by slug.

    A page whose dreaming edit is still waiting for a person is not asked about again, so a
    repeat night spends no model turn on it and adds nothing to the queue.
    """

    unreachable = {page.id for page in snapshot.orphans}
    candidates = [
        page
        for page in snapshot.pages
        if page.native
        and page.id not in snapshot.waiting_page_ids
        and page.id not in snapshot.phrasing_checked_page_ids
        and page.page_type != "index"
        and not any(line.startswith("Also asked as:") for line in split_notes(page.body)[1])
    ]
    candidates.sort(key=lambda page: (page.id not in unreachable, page.slug))
    room = MAX_WAITING_EDITS - len(snapshot.waiting_page_ids)
    return candidates[: max(0, min(MAX_PHRASED_PAGES, room))]


def plan_phrasing(
    snapshot: Snapshot, phrases_by_slug: Mapping[str, Sequence[object]]
) -> list[Change]:
    by_slug = {page.slug: page for page in snapshot.pages}
    changes: list[Change] = []
    for slug, raw in sorted(phrases_by_slug.items()):
        page = by_slug.get(slug)
        if page is None or not page.native:
            continue
        phrases = clean_phrases(page, raw)
        if not phrases:
            continue
        digest = hashlib.sha256("|".join(phrases).encode()).hexdigest()[:10]
        changes.append(
            Change(
                kind="phrasing",
                page_slug=slug,
                note_label="Also asked as",
                note=" | ".join(phrases),
                why=(
                    f"People may ask about “{page.title}” in words the page does not use. "
                    f"{len(phrases)} other way{'s' if len(phrases) != 1 else ''} of asking "
                    f"({'; '.join('“' + p + '”' for p in phrases)}) are added so a question "
                    "in other words still finds it."
                ),
                key=f"phrasing:{slug}:{digest}",
            )
        )
    return changes


# ---------------------------------------------------------------------------- writing


@dataclass(slots=True)
class Outcome:
    kind: str
    page_slug: str
    page_title: str
    why: str
    note: str
    related_slugs: tuple[str, ...]
    action: str  # proposed | already_waiting | unchanged | skipped_dismissed | held_back
    edit_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "page_slug": self.page_slug,
            "page_title": self.page_title,
            "why": self.why,
            "note": self.note,
            "related_slugs": list(self.related_slugs),
            "action": self.action,
            "edit_id": self.edit_id,
        }


def _marker(changes: Sequence[Change]) -> str:
    digest = hashlib.sha256("|".join(sorted(c.key for c in changes)).encode()).hexdigest()[:16]
    return f"[dreaming-tending:{digest}]"


def write_proposals(
    context: KnowledgeRequestContext,
    snapshot: Snapshot,
    changes: Sequence[Change],
    *,
    night: date,
) -> list[Outcome]:
    """One proposed edit per page that has something new. Idempotent, and never accepts."""

    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        auto_apply = tending_auto_apply_enabled(context.organization_id, using=alias)
    by_slug = {page.slug: page for page in snapshot.pages}
    grouped: dict[str, list[Change]] = defaultdict(list)
    for change in changes:
        grouped[change.page_slug].append(change)
    outcomes: list[Outcome] = []
    waiting = len(snapshot.waiting_page_ids)
    rank = {"conflict": 0, "stale": 0, "link": 1, "phrasing": 2, "insight": 3}
    order = sorted(grouped, key=lambda slug: (min(rank[c.kind] for c in grouped[slug]), slug))
    for slug in order:
        page_changes = grouped[slug]
        if slug not in by_slug and all(c.kind == "insight" for c in page_changes):
            change = page_changes[0]
            theme_title = slug.removeprefix("pattern-").replace("-", " ").title()
            page_title = f"Sequence Pattern: {theme_title}"
            with transaction.atomic(using=alias):
                _bind_database_scope(context, using=alias)
                existing_page = (
                    BrainPage.all_objects.using(alias)
                    .filter(organization_id=context.organization_id, slug=slug)
                    .first()
                )
            if existing_page is not None:
                if existing_page.status == BrainPage.Status.PROPOSED:
                    action = "already_waiting"
                elif existing_page.status == BrainPage.Status.ACCEPTED:
                    action = "unchanged"
                else:
                    action = "skipped_dismissed"
                outcomes.append(
                    Outcome(
                        kind=change.kind,
                        page_slug=slug,
                        page_title=existing_page.title or page_title,
                        why=change.why,
                        note=change.note,
                        related_slugs=change.related_slugs,
                        action=action,
                        edit_id=None,
                    )
                )
                continue
            if waiting >= MAX_WAITING_EDITS:
                outcomes.append(
                    Outcome(
                        kind=change.kind,
                        page_slug=slug,
                        page_title=page_title,
                        why=change.why,
                        note=change.note,
                        related_slugs=change.related_slugs,
                        action="held_back",
                        edit_id=None,
                    )
                )
                continue
            related_links = "\n".join(
                f"- [[{by_slug[rel].title}]]" if rel in by_slug else f"- `{rel}`"
                for rel in change.related_slugs
            )
            evidence_body = (
                f"{change.why}.\n\n"
                f"**Evidence:**\n"
                f"- Observed: {night.isoformat()}\n"
                f"- Related outcomes:\n{related_links}\n"
            )
            source_ref = (
                f"dreaming:outcomes:{night.isoformat()}:{','.join(change.related_slugs[:3])}"[:512]
            )
            try:
                propose_page(
                    context,
                    page_type="sequence-pattern",
                    title=page_title,
                    slug=slug,
                    body=evidence_body,
                    as_of=snapshot.as_of,
                    author_kind="agent",
                    folder="playbooks",
                    claims=[
                        {
                            "text": change.why,
                            "source_ref": source_ref,
                            "observed_at": snapshot.as_of,
                            "confidence": "medium",
                        }
                    ],
                )
                waiting += 1
                action = "proposed"
            except BrainReviewConflict:
                action = "already_waiting"
            outcomes.append(
                Outcome(
                    kind=change.kind,
                    page_slug=slug,
                    page_title=page_title,
                    why=change.why,
                    note=change.note,
                    related_slugs=change.related_slugs,
                    action=action,
                    edit_id=None,
                )
            )
            continue
        page = by_slug[slug]
        additions: dict[str, list[str]] = defaultdict(list)
        for change in page_changes:
            additions[change.note_label].append(change.note)
        new_body = merge_notes(page.body, additions)
        marker = _marker(page_changes)

        def outcome(action: str, change: Change, edit_id: str | None = None) -> Outcome:
            return Outcome(
                kind=change.kind,
                page_slug=slug,
                page_title=page.title,
                why=change.why,
                note=change.note,
                related_slugs=change.related_slugs,
                action=action,
                edit_id=edit_id,
            )

        if new_body.strip() == page.body.strip():
            outcomes.extend(outcome("unchanged", c) for c in page_changes)
            continue
        with transaction.atomic(using=alias):
            _bind_database_scope(context, using=alias)
            edits = list(
                BrainPageEdit.all_objects.using(alias)
                .filter(
                    organization_id=context.organization_id,
                    page_id=page.id,
                    proposed_by__startswith=DREAMING_ACTOR_PREFIX,
                )
                .order_by("created_at")
            )
            has_any_pending_edit = False
            has_pending_claim = False
            if auto_apply:
                has_any_pending_edit = (
                    BrainPageEdit.all_objects.using(alias)
                    .filter(
                        organization_id=context.organization_id,
                        page_id=page.id,
                        status=BrainPageEdit.Status.PROPOSED,
                    )
                    .exists()
                )
                has_pending_claim = (
                    BrainClaim.objects.for_organization(context.organization_id)
                    .using(alias)
                    .filter(
                        page_id=page.id,
                        status=BrainClaim.Status.PROPOSED,
                        review_decisions__isnull=True,
                    )
                    .exists()
                )
        dismissed = any(
            e.status == BrainPageEdit.Status.DISMISSED and marker in e.reason for e in edits
        )
        open_edit = next((e for e in edits if e.status == BrainPageEdit.Status.PROPOSED), None)
        if dismissed:
            outcomes.extend(outcome("skipped_dismissed", c) for c in page_changes)
            continue
        if open_edit is not None:
            outcomes.extend(
                outcome("already_waiting", c, str(open_edit.id)) for c in page_changes
            )
            continue
        summary = "; ".join(sorted({c.kind for c in page_changes}))
        can_auto_apply = (
            auto_apply
            and page.native
            and all(c.kind in AUTO_APPLICABLE_KINDS for c in page_changes)
            and not has_any_pending_edit
            and not has_pending_claim
        )
        if can_auto_apply:
            with transaction.atomic(using=alias):
                _bind_database_scope(context, using=alias)
                db_page = (
                    BrainPage.objects.for_organization(context.organization_id)
                    .using(alias)
                    .select_for_update()
                    .filter(id=page.id, status=BrainPage.Status.ACCEPTED)
                    .first()
                )
                if db_page is not None:
                    accepted_claims = list(
                        BrainClaim.objects.for_organization(context.organization_id)
                        .using(alias)
                        .filter(page=db_page, status=BrainClaim.Status.ACCEPTED)
                        .order_by("observed_at", "id")
                    )
                    latest = (
                        BrainPageRevision.objects.for_organization(context.organization_id)
                        .using(alias)
                        .filter(page=db_page)
                        .order_by("-version")
                        .first()
                    )
                    base_ver = latest.version if latest else 0
                    db_page.body = new_body
                    db_page.save(update_fields=["body", "updated_at"])
                    revision = BrainPageRevision.objects.using(alias).create(
                        organization_id=context.organization_id,
                        page=db_page,
                        version=base_ver + 1,
                        page_type=db_page.page_type,
                        title=db_page.title,
                        body=new_body,
                        business_metadata=db_page.business_metadata,
                        as_of=db_page.as_of,
                        claims=[
                            {
                                "id": str(c.id),
                                "text": c.text,
                                "source_ref": c.source_ref,
                                "observed_at": c.observed_at.isoformat(),
                                "confidence": c.confidence,
                            }
                            for c in accepted_claims
                        ],
                        accepted_by=context.actor_id,
                        reason=f"Nightly dreaming auto-apply {night.isoformat()}: {summary}. {marker}",
                    )
                    BrainPageEdit.objects.using(alias).create(
                        organization_id=context.organization_id,
                        page=db_page,
                        title=db_page.title,
                        body=new_body,
                        reason=f"Nightly dreaming auto-apply {night.isoformat()}: {summary}. {marker}",
                        proposed_by=context.actor_id,
                        base_version=base_ver,
                        status=BrainPageEdit.Status.ACCEPTED,
                        decided_by=context.actor_id,
                        revision=revision,
                    )
                    if not (
                        BrainReviewDecision.objects.for_organization(context.organization_id)
                        .using(alias)
                        .filter(page=db_page, claim__isnull=True)
                        .exists()
                    ):
                        BrainReviewDecision.objects.using(alias).create(
                            organization_id=context.organization_id,
                            page=db_page,
                            claim=None,
                            outcome=BrainReviewDecision.Outcome.ACCEPTED,
                            actor_id=context.actor_id,
                            revision=revision,
                        )
                    sync_page_links(db_page)
                    outcomes.extend(
                        outcome("auto_applied", c, str(revision.id)) for c in page_changes
                    )
                    continue
        if waiting >= MAX_WAITING_EDITS:
            outcomes.extend(outcome("held_back", c) for c in page_changes)
            continue
        waiting += 1
        result = propose_page_edit(
            context,
            slug=slug,
            title=page.title,
            body=new_body,
            reason=f"Nightly dreaming {night.isoformat()}: {summary}. {marker}",
        )
        outcomes.extend(outcome("proposed", c, result["edit_id"]) for c in page_changes)
    return outcomes


# ---------------------------------------------------------------------------- the night


def reconcile_links(organization_id: Any) -> dict[str, int]:
    """Make the link graph agree with accepted text. Derives; never accepts. Idempotent."""

    alias = current_tenant_db_alias()
    before = BrainLink.all_objects.using(alias).filter(organization_id=organization_id).count()
    pages = list(
        BrainPage.objects.for_organization(organization_id)
        .using(alias)
        .filter(status=BrainPage.Status.ACCEPTED, body__contains="[[")
        .order_by("slug")[:MAX_PAGES_READ]
    )
    for page in pages:
        sync_page_links(page)
    after = BrainLink.all_objects.using(alias).filter(organization_id=organization_id).count()
    return {"pages_checked": len(pages), "links_before": before, "links_after": after}


def brain_counts(snapshot: Snapshot) -> dict[str, int]:
    return {
        "pages": len(snapshot.pages),
        "links": snapshot.link_count,
        "orphan_pages": len(snapshot.orphans),
    }


def _ask_phraser(
    phraser: PagePhraser, organization_id: Any, pages: Sequence[PageView]
) -> tuple[dict[str, Sequence[object]], int]:
    requests = [
        PhrasingRequest(
            slug=page.slug,
            title=page.title,
            text=_quote_page(page),
        )
        for page in pages
    ]
    phrases: dict[str, Sequence[object]] = {}
    turns = 0
    for start in range(0, len(requests), PHRASE_BATCH):
        result = phraser(organization_id, requests[start : start + PHRASE_BATCH])
        turns += result.model_turns
        phrases.update(result.phrases)
    return phrases, turns


def _quote_page(page: PageView) -> str:
    main = split_notes(page.body)[0]
    claims = " ".join(c.text for c in page.claims)
    return " ".join(f"{main} {claims}".split())[:900]


@dataclass(slots=True)
class TendingResult:
    before: dict[str, int]
    after: dict[str, int]
    links_written: int
    outcomes: list[Outcome] = field(default_factory=list)
    phrasing: dict[str, Any] = field(default_factory=dict)
    model_turns: int = 0

    def as_dict(self) -> dict[str, Any]:
        proposed = [o for o in self.outcomes if o.action == "proposed"]
        return {
            "before": self.before,
            "after": self.after,
            "links_written": self.links_written,
            "changes": [o.as_dict() for o in self.outcomes],
            "proposed_edits": len({(o.edit_id or o.page_slug) for o in proposed}),
            "found": {
                "unlinked_pages": self.before["orphan_pages"],
                "conflicts": len({(o.page_slug, o.why) for o in self.outcomes if o.kind == "conflict"}),
                "stale": len({(o.page_slug, o.why) for o in self.outcomes if o.kind == "stale"}),
            },
            "phrasing": self.phrasing,
            "model_turns": self.model_turns,
        }


def tend_brain(
    context: KnowledgeRequestContext,
    *,
    night: date,
    as_of: datetime,
    phraser: PagePhraser | None = None,
) -> TendingResult:
    """One night of tending for one organization. Writes only proposed edits and derived links."""

    alias = current_tenant_db_alias()
    organization_id = context.organization_id
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        links = reconcile_links(organization_id)
        snapshot = load_snapshot(organization_id, as_of=as_of)
    before = brain_counts(snapshot)
    phrasing: dict[str, Any] = {"status": "skipped", "reason": "no phrasing provider registered"}
    if len(snapshot.waiting_page_ids) >= MAX_WAITING_EDITS:
        phrasing = {
            "status": "held_back",
            "reason": f"{len(snapshot.waiting_page_ids)} dreaming changes are already waiting for review",
        }
    phrases: dict[str, Sequence[object]] = {}
    turns = 0
    provider = phraser if phraser is not None else get_page_phraser()
    if provider is not None and phrasing["status"] != "held_back":
        targets = pages_needing_phrasing(snapshot)
        try:
            phrases, turns = _ask_phraser(provider, organization_id, targets)
            phrasing = {"status": "completed", "pages_asked": len(targets)}
        except PhrasingUnavailableError as exc:
            phrasing = {"status": "unavailable", "reason": str(exc)}
    changes = [
        *plan_links(snapshot),
        *plan_conflicts(snapshot),
        *plan_phrasing(snapshot, phrases),
        *plan_insights(snapshot),
    ]
    outcomes = write_proposals(context, snapshot, changes, night=night)
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        after = brain_counts(load_snapshot(organization_id, as_of=as_of))
    return TendingResult(
        before=before,
        after=after,
        links_written=max(0, links["links_after"] - links["links_before"]),
        outcomes=outcomes,
        phrasing=phrasing,
        model_turns=turns,
    )


__all__ = [
    "Change",
    "NOTES_HEADING",
    "Snapshot",
    "TendingResult",
    "load_snapshot",
    "merge_notes",
    "plan_conflicts",
    "plan_insights",
    "plan_links",
    "plan_phrasing",
    "reconcile_links",
    "split_notes",
    "tend_brain",
    "write_proposals",
]
