"""Review signals nightly dreaming reads from the Brain's own tables, and what it notices in them.

The capacity reads in :mod:`dreaming_providers` come from a platform surface. These come from
what people already did in the Brain: pages they accepted or dismissed, edits proposed to a
page, and accepted pages nobody linked. Other surfaces add their own signals (trainer picks,
content edits) through :func:`register_signal_loader`; this module never imports them.

Every read here is one stored fact with a stable id (``read_id``), so an observation cites
rows a person can open. Nothing is invented: a window with no rows gives no reads and no
observation.

WHICH PAGES A READ MAY NAME

An observation becomes a proposal the whole workspace reads, and its read summaries name
page titles, claim text and source references. The night therefore reads only pages
:func:`brain_audience.org_audience_page_ids` admits: a level and target an unresolved
system reader resolves, and -- for a source-backed page -- a projection still current,
eligible and requiring no access grant. A ``team``, ``role`` or ``private`` page, a page at
an unresolvable level, and a page whose projection needs a grant the workspace audience does
not hold are never read, so their titles, claims and source references cannot reach a
nightly observation.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from django.db.models import Count

from tenancy.connection_manager import current_tenant_db_alias

from .brain_audience import org_audience_page_ids
from .dreaming_providers import READ_WINDOW_WEEKS
from .models import BrainClaim, BrainLink, BrainPage, BrainPageEdit, BrainReviewDecision

UNLINKED_PAGES = "unlinked_accepted_pages"
EDIT_CHURN = "page_edit_churn"
REVIEW_DISMISSALS = "review_dismissals"
IMPORTED_SOURCE_RELATIONSHIP = "imported_source_relationship"

#: Where each observation is shown. ``surface`` is part of the consolidation key.
SURFACES = {
    UNLINKED_PAGES: "brain_links",
    EDIT_CHURN: "brain_edits",
    REVIEW_DISMISSALS: "brain_review",
    IMPORTED_SOURCE_RELATIONSHIP: "brain_imports",
}

#: Rule thresholds. A rate rule needs a floor of rows before it speaks.
MIN_UNLINKED_PAGES = 2
MIN_CHURN_PAGES = 1
CHURN_EDITS_PER_PAGE = 2
MIN_REVIEWED = 4
MIN_DISMISSAL_RATE = 0.5
MAX_CITED_READS = 25

#: Approved pieces read per night when looking for imported relationships. Bounded like
#: every other read here, so one large corpus cannot make a night unbounded.
MAX_IMPORTED_PIECES_READ = 200
#: What makes two pieces "about the same subject": either one shared term in both titles,
#: or this many shared terms across title and claim text.
IMPORTED_SHARED_TERMS = 2

#: Source-reference prefixes that are NOT an import. They name text a person typed, a
#: previous dreaming night, or the Brain's own machinery, so they cannot establish that a
#: piece came from outside the workspace.
_NON_IMPORT_SOURCE_PREFIXES = frozenset(
    {
        "add-knowledge",
        "aria-chat",
        "brain_page_edits",
        "brain_page_unlinked",
        "brain_review",
        "dreaming",
    }
)


@dataclass(frozen=True, slots=True)
class SignalRead:
    """One cited signal: the period-read fields dreaming cites, plus a plain summary."""

    read_id: str
    organization_id: str
    observation_type: str
    period_start: date
    period_end: date
    population_size: int
    measured_count: int
    actual: float
    target: float
    measured_at: datetime
    summary: str


@dataclass(frozen=True, slots=True)
class SignalObservation:
    observation_id: str
    observation_type: str
    surface: str
    organization_id: str
    population_id: str
    status: str
    claim: str
    falsifier: str
    sources: Sequence[SignalRead]
    arithmetic: None = None
    suppression_reasons: Sequence[str] = field(default_factory=tuple)


SignalLoader = Callable[[uuid.UUID, date, int], Sequence[SignalRead]]
_extra_loaders: list[SignalLoader] = []


def register_signal_loader(loader: SignalLoader) -> None:
    """Add a loader owned by another surface. Called at app startup; a repeat is ignored."""

    if loader not in _extra_loaders:
        _extra_loaders.append(loader)


def _window(as_of: date, weeks: int) -> tuple[datetime, datetime]:
    end = datetime.combine(as_of, datetime.min.time(), tzinfo=timezone.utc) + timedelta(days=1)
    return end - timedelta(weeks=weeks), end


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def load_signal_reads(
    organization_id: uuid.UUID, as_of: date, *, weeks: int = READ_WINDOW_WEEKS
) -> list[SignalRead]:
    """Brain signals plus every registered extra, for one organization, ended by ``as_of``."""

    reads = [
        *_unlinked_page_reads(organization_id, as_of),
        *_edit_churn_reads(organization_id, as_of, weeks),
        *_review_decision_reads(organization_id, as_of, weeks),
        *_imported_source_reads(organization_id, as_of),
    ]
    for loader in _extra_loaders:
        reads.extend(loader(organization_id, as_of, weeks))
    return reads


def _unlinked_page_reads(organization_id: uuid.UUID, as_of: date) -> list[SignalRead]:
    alias = current_tenant_db_alias()
    linked: set[uuid.UUID] = set()
    for source_id, target_id in BrainLink.all_objects.using(alias).filter(
        organization_id=organization_id
    ).values_list("source_page_id", "target_page_id"):
        linked.add(source_id)
        linked.add(target_id)
    candidates = list(
        BrainPage.all_objects.using(alias)
        .filter(
            organization_id=organization_id,
            status=BrainPage.Status.ACCEPTED,
            source_projection_id__isnull=True,
        )
        .exclude(slug__startswith="integration-outcome-")
        .order_by("created_at", "id")
    )
    audience = org_audience_page_ids(
        candidates, organization_id=organization_id, using=alias, as_of=as_of
    )
    reads = []
    for page in candidates:
        if page.id not in audience:
            continue
        if page.id in linked:
            continue
        reads.append(
            SignalRead(
                read_id=f"brain_page_unlinked:{page.slug}",
                organization_id=str(organization_id),
                observation_type=UNLINKED_PAGES,
                period_start=as_of,
                period_end=as_of,
                population_size=1,
                measured_count=1,
                actual=0,
                target=1,
                measured_at=_aware(page.updated_at),
                summary=(
                    f"Accepted page {page.slug} ({page.title}) has no link to or from any "
                    "other page."
                ),
            )
        )
    return reads


def _edit_churn_reads(organization_id: uuid.UUID, as_of: date, weeks: int) -> list[SignalRead]:
    alias = current_tenant_db_alias()
    start, end = _window(as_of, weeks)
    rows = list(
        BrainPageEdit.all_objects.using(alias)
        .filter(organization_id=organization_id, created_at__gte=start, created_at__lt=end)
        .values("page_id", "page__slug", "page__title")
        .annotate(edits=Count("id"))
        .filter(edits__gte=CHURN_EDITS_PER_PAGE)
        .order_by("-edits", "page__slug")
    )
    if rows:
        # The read names the page, so the page must be one this audience may name.
        pages = list(
            BrainPage.all_objects.using(alias).filter(
                organization_id=organization_id, id__in=[row["page_id"] for row in rows]
            )
        )
        audience = org_audience_page_ids(
            pages, organization_id=organization_id, using=alias, as_of=as_of
        )
        rows = [row for row in rows if row["page_id"] in audience]
    return [
        SignalRead(
            read_id=f"brain_page_edits:{row['page__slug']}:{start.date()}:{end.date()}",
            organization_id=str(organization_id),
            observation_type=EDIT_CHURN,
            period_start=start.date(),
            period_end=end.date() - timedelta(days=1),
            population_size=1,
            measured_count=1,
            actual=row["edits"],
            target=CHURN_EDITS_PER_PAGE,
            measured_at=end,
            summary=(
                f"Page {row['page__slug']} ({row['page__title']}) had {row['edits']} edits "
                f"proposed between {start.date()} and {(end - timedelta(days=1)).date()}."
            ),
        )
        for row in rows
    ]


def _review_decision_reads(
    organization_id: uuid.UUID, as_of: date, weeks: int
) -> list[SignalRead]:
    """One read per week that had reviews: ``actual`` dismissed of ``target`` decided."""

    alias = current_tenant_db_alias()
    start, end = _window(as_of, weeks)
    per_week: dict[date, list[int]] = defaultdict(lambda: [0, 0])
    for created_at, outcome in BrainReviewDecision.all_objects.using(alias).filter(
        organization_id=organization_id, created_at__gte=start, created_at__lt=end
    ).values_list("created_at", "outcome"):
        day = _aware(created_at).date()
        week_start = day - timedelta(days=day.weekday())
        per_week[week_start][1] += 1
        if outcome == BrainReviewDecision.Outcome.DISMISSED:
            per_week[week_start][0] += 1
    reads = []
    for week_start in sorted(per_week):
        dismissed, decided = per_week[week_start]
        reads.append(
            SignalRead(
                read_id=f"brain_review:{week_start.isoformat()}",
                organization_id=str(organization_id),
                observation_type=REVIEW_DISMISSALS,
                period_start=week_start,
                period_end=week_start + timedelta(days=6),
                population_size=decided,
                measured_count=decided,
                actual=dismissed,
                target=decided,
                measured_at=end,
                summary=(
                    f"Week of {week_start.isoformat()}: reviewers decided {decided} Brain "
                    f"proposals and dismissed {dismissed}."
                ),
            )
        )
    return reads


def _imported_source_reads(
    organization_id: uuid.UUID, as_of: date
) -> list[SignalRead]:
    """One read per approved imported piece that shares a subject with another, unlinked.

    A piece is *imported* when its accepted claim's ``source_ref`` names an outside source
    (``<provider>:<ref>``) rather than one of the Brain's own prefixes. Two pieces from
    *different* providers that share a subject and are not linked are a relationship nobody
    has recorded. Each read states its own import reference and the partner it shares a
    subject with, so every claim the proposal carries names one approved piece and the
    outside source it came from.

    Only source-backed pages (``source_projection_id`` set: accepted imported knowledge,
    mirrored read-only) are read here. A native imported page is one a person can still
    edit, and link tending already proposes the link between such pages; proposing a second
    page about the same pair would put the same relationship in the queue twice. A
    source-backed page refuses every edit (``brain_review`` answers "source-backed Brain
    pages are read-only"), so a proposal is the only way the Brain can record it.

    Both the piece and its partner must be in the org audience: a source-backed page whose
    projection is not current, not eligible or needs an access grant this audience does not
    hold is not read, so neither its title nor the source reference its claim names can be
    quoted into an org-wide proposal.
    """

    from .dreaming_tending import _terms

    alias = current_tenant_db_alias()
    candidates = list(
        BrainPage.all_objects.using(alias)
        .filter(
            organization_id=organization_id,
            status=BrainPage.Status.ACCEPTED,
            source_projection_id__isnull=False,
        )
        .exclude(slug__startswith="integration-outcome-")
        .order_by("as_of", "id")[:MAX_IMPORTED_PIECES_READ]
    )
    audience = org_audience_page_ids(
        candidates, organization_id=organization_id, using=alias, as_of=as_of
    )
    pages = [page for page in candidates if page.id in audience]
    if len(pages) < 2:
        return []
    first_import: dict[uuid.UUID, BrainClaim] = {}
    for claim in (
        BrainClaim.all_objects.using(alias)
        .filter(
            organization_id=organization_id,
            page_id__in=[page.id for page in pages],
            status=BrainClaim.Status.ACCEPTED,
        )
        .order_by("observed_at", "id")
    ):
        source_ref = str(claim.source_ref or "").strip()
        provider, separator, _rest = source_ref.partition(":")
        if not separator or not provider or provider in _NON_IMPORT_SOURCE_PREFIXES:
            continue
        first_import.setdefault(claim.page_id, claim)
    pieces = [(page, first_import[page.id]) for page in pages if page.id in first_import]
    if len(pieces) < 2:
        return []

    linked: set[frozenset[uuid.UUID]] = set()
    for source_id, target_id in BrainLink.all_objects.using(alias).filter(
        organization_id=organization_id
    ).values_list("source_page_id", "target_page_id"):
        linked.add(frozenset((source_id, target_id)))

    title_terms = {page.id: _terms(page.title) for page, _claim in pieces}
    body_terms = {
        page.id: _terms(f"{page.title} {page.body} {claim.text}") for page, claim in pieces
    }
    # Each piece's best unlinked partner from a different source: most shared terms first,
    # then the earlier slug, so a night's read is the same read on every re-run.
    partner: dict[uuid.UUID, tuple[BrainPage, set[str]]] = {}
    for index, (page_a, claim_a) in enumerate(pieces):
        for page_b, claim_b in pieces[index + 1 :]:
            if frozenset((page_a.id, page_b.id)) in linked:
                continue
            if claim_a.source_ref.partition(":")[0] == claim_b.source_ref.partition(":")[0]:
                # One source imported twice is one context, not two pieces to relate.
                continue
            shared = title_terms[page_a.id] & title_terms[page_b.id]
            if not shared:
                shared = body_terms[page_a.id] & body_terms[page_b.id]
                if len(shared) < IMPORTED_SHARED_TERMS:
                    continue
            for page, other in ((page_a, page_b), (page_b, page_a)):
                previous = partner.get(page.id)
                if previous is None or (-len(shared), other.slug) < (
                    -len(previous[1]),
                    previous[0].slug,
                ):
                    partner[page.id] = (other, shared)
    reads: list[SignalRead] = []
    for page, claim in pieces:
        found = partner.get(page.id)
        if found is None:
            continue
        other, shared = found
        subjects = ", ".join(sorted(shared)[:3])
        reads.append(
            SignalRead(
                read_id=f"brain_imported_piece:{page.slug}",
                organization_id=str(organization_id),
                observation_type=IMPORTED_SOURCE_RELATIONSHIP,
                period_start=as_of,
                period_end=as_of,
                population_size=1,
                measured_count=1,
                actual=0,
                target=1,
                measured_at=_aware(claim.observed_at),
                summary=(
                    f"Approved piece “{page.title}” imported from "
                    f"{claim.source_ref.partition(':')[0]} ({claim.source_ref}) shares "
                    f"{subjects} with “{other.title}”, imported from a different source; "
                    "the two are not linked."
                ),
            )
        )
        if len(reads) >= MAX_CITED_READS:
            break
    return reads


def _imported_relationship_rule(by_type, as_of: datetime) -> SignalObservation | None:
    reads = by_type.get(IMPORTED_SOURCE_RELATIONSHIP, [])
    if not reads:
        return None
    return _observation(
        IMPORTED_SOURCE_RELATIONSHIP,
        SURFACES[IMPORTED_SOURCE_RELATIONSHIP],
        reads,
        claim=(
            f"{len(reads)} approved pieces imported from different sources concern the same "
            "subject and are not linked, so a reader of one cannot reach the others. "
            "Proposed: relate each pair so the pieces are reachable from each other."
        ),
        falsifier=(
            "This is wrong if a later night finds these pieces linked, or the two pieces do "
            "not concern the same subject."
        ),
        as_of=as_of,
        population_id="imported-pieces",
    )


def compute_signal_observations(
    reads: Sequence[SignalRead], as_of: datetime
) -> list[SignalObservation]:
    """Turn signal reads into observations. A rule with too few rows says nothing."""

    by_type: dict[str, list[SignalRead]] = defaultdict(list)
    for read in reads:
        by_type[read.observation_type].append(read)
    observations: list[SignalObservation] = []
    for rule in (
        _unlinked_rule,
        _churn_rule,
        _dismissal_rule,
        _imported_relationship_rule,
    ):
        observation = rule(by_type, as_of)
        if observation is not None:
            observations.append(observation)
    for observation_type, group in sorted(by_type.items()):
        if observation_type in SURFACES:
            continue
        observation = _rate_rule(observation_type, group, as_of)
        if observation is not None:
            observations.append(observation)
    return observations


def _observation(
    observation_type: str,
    surface: str,
    sources: Sequence[SignalRead],
    *,
    claim: str,
    falsifier: str,
    as_of: datetime,
    population_id: str,
) -> SignalObservation:
    return SignalObservation(
        observation_id=f"{observation_type}:{surface}:{as_of.date().isoformat()}",
        observation_type=observation_type,
        surface=surface,
        organization_id=sources[0].organization_id,
        population_id=population_id,
        status="stated",
        claim=claim,
        falsifier=falsifier,
        sources=tuple(sources[:MAX_CITED_READS]),
    )


def _unlinked_rule(by_type, as_of: datetime) -> SignalObservation | None:
    reads = by_type.get(UNLINKED_PAGES, [])
    if len(reads) < MIN_UNLINKED_PAGES:
        return None
    return _observation(
        UNLINKED_PAGES,
        SURFACES[UNLINKED_PAGES],
        reads,
        claim=(
            f"{len(reads)} accepted pages have no link to or from any other page, so a "
            "reader of one cannot reach the rest. Proposed: link each to the category or "
            "page it belongs with."
        ),
        falsifier=(
            "This is wrong if, on a later night, these pages have links, or the count falls "
            f"below {MIN_UNLINKED_PAGES}."
        ),
        as_of=as_of,
        population_id="accepted-pages",
    )


def _churn_rule(by_type, as_of: datetime) -> SignalObservation | None:
    reads = by_type.get(EDIT_CHURN, [])
    if len(reads) < MIN_CHURN_PAGES:
        return None
    total = int(sum(read.actual for read in reads))
    return _observation(
        EDIT_CHURN,
        SURFACES[EDIT_CHURN],
        reads,
        claim=(
            f"{len(reads)} page(s) took {total} proposed edits in the window, at least "
            f"{CHURN_EDITS_PER_PAGE} each. A page edited this often may need a rewrite, or "
            "a retirement, rather than another edit."
        ),
        falsifier="This is wrong if the next window shows these pages with fewer than two edits.",
        as_of=as_of,
        population_id="edited-pages",
    )


def _dismissal_rule(by_type, as_of: datetime) -> SignalObservation | None:
    reads = by_type.get(REVIEW_DISMISSALS, [])
    decided = sum(read.target for read in reads)
    dismissed = sum(read.actual for read in reads)
    if decided < MIN_REVIEWED or dismissed / decided < MIN_DISMISSAL_RATE:
        return None
    return _observation(
        REVIEW_DISMISSALS,
        SURFACES[REVIEW_DISMISSALS],
        reads,
        claim=(
            f"Reviewers dismissed {int(dismissed)} of {int(decided)} Brain proposals in the "
            "window. Proposals of this kind are being skipped; review what the proposer "
            "writes before it proposes more."
        ),
        falsifier=(
            f"This is wrong if the dismissal rate falls under {int(MIN_DISMISSAL_RATE * 100)}% "
            "in the next window."
        ),
        as_of=as_of,
        population_id="reviewers",
    )


def _rate_rule(
    observation_type: str, reads: Sequence[SignalRead], as_of: datetime
) -> SignalObservation | None:
    """A registered extra signal whose reads carry ``actual`` events of ``target`` total."""

    total = sum(read.target for read in reads)
    hits = sum(read.actual for read in reads)
    if total < MIN_REVIEWED or hits / total < MIN_DISMISSAL_RATE:
        return None
    label = observation_type.replace("_", " ")
    return _observation(
        observation_type,
        observation_type.split("_", 1)[0],
        reads,
        claim=f"{int(hits)} of {int(total)} recorded cases show {label}.",
        falsifier=f"This is wrong if the next window shows fewer than half of cases as {label}.",
        as_of=as_of,
        population_id=observation_type,
    )


__all__ = [
    "EDIT_CHURN",
    "IMPORTED_SOURCE_RELATIONSHIP",
    "REVIEW_DISMISSALS",
    "SURFACES",
    "UNLINKED_PAGES",
    "SignalLoader",
    "SignalObservation",
    "SignalRead",
    "compute_signal_observations",
    "load_signal_reads",
    "register_signal_loader",
]
