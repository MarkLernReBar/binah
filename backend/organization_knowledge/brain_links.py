"""Company Brain wikilinks, filing and backlinks (phase 1).

One resolver, three readers. ``resolve_wikilink`` is the only place a
``[[Title]]`` becomes a page; ``sync_page_links`` writes ``BrainLink`` rows from
it, and backlinks, the link graph and the needs-a-home list all read those rows
or call the resolver again. Nothing here keeps a parallel store.

Resolution (per tenant): a link resolves to the page whose slug equals the
canonical slug of the text, or whose title equals the text ignoring case and
spacing. Exactly one distinct page resolves; several are ``ambiguous`` and are
refused, never guessed; none is ``unresolved``. Refused and unresolved links
are listed under "needs a home" with the page that wrote them, never dropped.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias

from .brain_ontology import OntologyError, accepted_roles, resolve_predicate
from .models import BrainLink, BrainPage
from .wiki_articles import canonical_slug, parse_wiki_links

#: A neighbour page type with more than this many members in one graph view is
#: shown as one group node instead of one node each.
DENSE_GROUP_THRESHOLD = 8
#: Ceiling on rows any one read returns.
MAX_ROWS = 500

RESOLVED = "resolved"
UNRESOLVED = "unresolved"
AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class LinkResolution:
    target: str
    status: str
    page: BrainPage | None = None
    candidates: tuple[BrainPage, ...] = ()


def _norm(text: str) -> str:
    return " ".join(str(text or "").split())


def resolve_wikilink(organization_id: uuid.UUID, target: str) -> LinkResolution:
    """Resolve one ``[[target]]`` inside ``organization_id`` only."""

    text = _norm(target)
    slug = canonical_slug(text)
    if not slug:
        return LinkResolution(target=text, status=UNRESOLVED)
    pages = BrainPage.objects.for_organization(organization_id)
    found: dict[uuid.UUID, BrainPage] = {}
    for page in pages.filter(slug=slug):
        found[page.id] = page
    for page in pages.filter(title__iexact=text):
        found[page.id] = page
    candidates = tuple(sorted(found.values(), key=lambda p: (p.slug, str(p.id))))
    if len(candidates) == 1:
        return LinkResolution(text, RESOLVED, candidates[0], candidates)
    if candidates:
        return LinkResolution(text, AMBIGUOUS, None, candidates)
    return LinkResolution(text, UNRESOLVED)


def resolve_page_links(page: BrainPage) -> list[tuple[Any, LinkResolution]]:
    """Every distinct link in the page body paired with its resolution."""

    return [
        (link, resolve_wikilink(page.organization_id, link.target_title))
        for link in parse_wiki_links(page.body, self_slug=page.slug)
    ]


def sync_page_links(page: BrainPage) -> dict[str, list[str]]:
    """Make the page's stored outgoing links equal what its body resolves to.

    Returns the refused and unresolved targets so the caller can surface them;
    the same two lists are what ``needs_a_home`` reports.
    """

    with transaction.atomic(using=current_tenant_db_alias()):
        wanted: dict[tuple[uuid.UUID, str], None] = {}
        report: dict[str, list[str]] = {RESOLVED: [], UNRESOLVED: [], AMBIGUOUS: []}
        for link, resolution in resolve_page_links(page):
            report[resolution.status].append(link.target_title)
            if resolution.page is None or resolution.page.id == page.id:
                continue
            wanted[(resolution.page.id, link.alias or link.target_title)] = None
        existing = BrainLink.objects.for_organization(page.organization_id).filter(
            source_page=page
        )
        # A typed link was written on purpose; only an untyped wikilink follows the body.
        stale = [
            row.id
            for row in existing
            if row.predicate is None and (row.target_page_id, row.anchor_text) not in wanted
        ]
        if stale:
            BrainLink.objects.for_organization(page.organization_id).filter(
                id__in=stale
            ).delete()
        have = {(row.target_page_id, row.anchor_text) for row in existing if row.id not in stale}
        for (target_id, anchor), _ in wanted.items():
            if (target_id, anchor) not in have:
                BrainLink.objects.create(
                    organization_id=page.organization_id,
                    source_page=page,
                    target_page_id=target_id,
                    anchor_text=anchor,
                )
        return report


def rebuild_links(organization_id: uuid.UUID) -> int:
    """Re-resolve every page body in the tenant (new titles can settle old links)."""

    count = 0
    for page in BrainPage.objects.for_organization(organization_id):
        sync_page_links(page)
        count += 1
    return count


def write_typed_link(
    organization_id: uuid.UUID,
    *,
    source_slug: str,
    target_slug: str,
    predicate: str,
    parent: str | None = None,
    anchor_text: str | None = None,
    as_of: Any = None,
    valid_to: Any = None,
    confidence: str | None = None,
    status: str = "proposed",
) -> BrainLink:
    """Write one typed link between two pages of the tenant, or refuse it by name.

    ``predicate`` must be a core predicate, or a ``tenant:`` predicate with a core
    ``parent``. A tenant predicate is stored as its parent (a reader that knows only the
    core list still understands it) and keeps its own name in ``predicate_label``. A link
    that already exists for the same source, target and anchor is typed in place, so a
    wikilink in the body and its typed meaning stay one row. Only an ``accepted`` link
    names its predicate on a graph.
    """

    core, label = resolve_predicate(predicate, parent)
    pages = BrainPage.objects.for_organization(organization_id)
    try:
        source = pages.get(slug=source_slug)
        target = pages.get(slug=target_slug)
    except BrainPage.DoesNotExist as exc:
        raise OntologyError("both pages of a typed link must exist in this organization") from exc
    if source.id == target.id:
        raise OntologyError("a typed link needs two different pages")
    anchor = str(anchor_text or target.title).strip()
    with transaction.atomic(using=current_tenant_db_alias()):
        link = BrainLink.objects.for_organization(organization_id).filter(
            source_page=source, target_page=target, anchor_text=anchor
        ).first() or BrainLink(
            organization_id=organization_id, source_page=source, target_page=target, anchor_text=anchor
        )
        link.predicate, link.predicate_label = core, label
        link.as_of, link.valid_to = as_of, valid_to
        link.confidence, link.status = confidence, status
        try:
            link.save()
        except ValidationError as exc:
            raise OntologyError("; ".join(exc.messages)) from exc
        return link


def file_page(organization_id: uuid.UUID, slug: str, folder: str) -> BrainPage:
    """Give a page its home. An empty folder is refused: filing means choosing one."""

    if not str(folder or "").strip():
        raise ValueError("choose a folder to file the page")
    page = BrainPage.objects.for_organization(organization_id).get(slug=slug)
    page.folder = folder
    page.save()
    return page


def needs_a_home(organization_id: uuid.UUID) -> dict[str, list[dict[str, Any]]]:
    """Pages with no folder, plus every link that did not resolve to one page."""

    pages = list(BrainPage.objects.for_organization(organization_id))
    unfiled = [
        {"slug": p.slug, "title": p.title, "page_type": p.page_type}
        for p in pages
        if not p.folder
    ][:MAX_ROWS]
    broken: list[dict[str, Any]] = []
    for page in pages:
        for link, resolution in resolve_page_links(page):
            if resolution.status == RESOLVED:
                continue
            broken.append(
                {
                    "source_slug": page.slug,
                    "source_title": page.title,
                    "target": link.target_title,
                    "reason": resolution.status,
                    "candidates": [c.slug for c in resolution.candidates],
                }
            )
    return {"unfiled_pages": unfiled, "unresolved_links": broken[:MAX_ROWS]}


def backlinks(organization_id: uuid.UUID, slug: str) -> list[dict[str, str]]:
    """Pages that link here, from the same stored links the resolver wrote."""

    page = BrainPage.objects.for_organization(organization_id).get(slug=slug)
    rows = (
        BrainLink.objects.for_organization(organization_id)
        .filter(target_page=page)
        .select_related("source_page")
        .order_by("source_page__slug", "anchor_text")[:MAX_ROWS]
    )
    return [
        {
            "slug": row.source_page.slug,
            "title": row.source_page.title,
            "page_type": row.source_page.page_type,
            "anchor_text": row.anchor_text,
        }
        for row in rows
    ]


BRAIN_KEY_PREFIX = "brain:"

#: A link in one of these states says "this relationship is not true". It draws no edge.
_NO_EDGE_STATUSES = ("retracted", "superseded")


def _names_predicate(link: BrainLink, now: Any) -> bool:
    """Whether the link may name its predicate now: accepted, and not ended."""

    return bool(
        link.predicate
        and link.status == "accepted"
        and (link.valid_to is None or link.valid_to > now)
    )


def brain_page_neighbors(context, page_key: str, *, limit: int = 100):
    """The ``PageNeighbors`` answer for a native Brain page, from its stored links.

    Native pages are not accepted-knowledge projections, so the projection edge read has
    no row for them. Their connections are the ``BrainLink`` rows already written by the
    resolver: the pages this page links to, and the pages that link to it.
    """

    from .services import KnowledgeNotFound
    from .wiki_graph_preview import (
        GraphPreviewNode,
        PageNeighbor,
        PageNeighborCaps,
        PageNeighborCoverage,
        PageNeighbors,
    )

    try:
        page_id = uuid.UUID(page_key[len(BRAIN_KEY_PREFIX):])
    except ValueError as exc:
        raise KnowledgeNotFound("Page unavailable") from exc
    org = context.organization_id
    page = (
        BrainPage.objects.for_organization(org)
        .filter(id=page_id, status=BrainPage.Status.ACCEPTED)
        .first()
    )
    if page is None:
        raise KnowledgeNotFound("Page unavailable")
    links = BrainLink.objects.for_organization(org).exclude(status__in=_NO_EDGE_STATUSES)
    accepted = BrainPage.Status.ACCEPTED
    now = timezone.now()
    outgoing = (
        links.filter(source_page=page, target_page__status=accepted)
        .select_related("target_page")
        .order_by("target_page__title", "anchor_text")
    )
    incoming = (
        links.filter(target_page=page, source_page__status=accepted)
        .select_related("source_page")
        .order_by("source_page__title", "anchor_text")
    )
    rows: list[Any] = []
    seen: set[tuple[Any, str]] = set()
    for direction, queryset, attr in (
        ("outgoing", outgoing, "target_page"),
        ("incoming", incoming, "source_page"),
    ):
        for link in queryset[: limit + 1]:
            other = getattr(link, attr)
            if other.id == page.id or (other.id, direction) in seen:
                continue
            seen.add((other.id, direction))
            rows.append(
                PageNeighbor(
                    id=f"{BRAIN_KEY_PREFIX}{other.id}",
                    kind="page",
                    label=other.title,
                    relationship=link.predicate if _names_predicate(link, now) else "page_mention",
                    direction=direction,
                )
            )
    truncated = len(rows) > limit
    rows = rows[:limit]
    return PageNeighbors(
        depth=1,
        page=GraphPreviewNode(id=page_key, kind="page", label=page.title),
        neighbors=rows,
        coverage=PageNeighborCoverage(
            rows=len(rows), relationships=len(rows), relationship_total=None, truncated=truncated
        ),
        caps=PageNeighborCaps(neighbors=limit),
    )


def _node(page: BrainPage) -> dict[str, Any]:
    node = {"kind": "page", "id": page.slug, "title": page.title, "page_type": page.page_type}
    roles = accepted_roles(page.roles)
    if roles:
        node["roles"] = roles
    return node


def link_graph(
    organization_id: uuid.UUID,
    *,
    focus_slug: str | None = None,
    group_threshold: int = DENSE_GROUP_THRESHOLD,
) -> dict[str, Any]:
    """Direct links only; a dense page type collapses into one group node.

    With ``focus_slug`` the view is that page and its direct neighbours;
    without it, the whole tenant. A page type with more than
    ``group_threshold`` members in the view (the focus page excepted) becomes
    ``group:<page_type>`` carrying its member slugs, and edges re-point to it.
    """

    links = (
        BrainLink.objects.for_organization(organization_id)
        .exclude(status__in=_NO_EDGE_STATUSES)
        .select_related("source_page", "target_page")
    )
    now = timezone.now()
    focus = None
    if focus_slug is not None:
        focus = BrainPage.objects.for_organization(organization_id).get(slug=focus_slug)
        links = links.filter(Q(source_page=focus) | Q(target_page=focus))
    links = list(links.order_by("source_page__slug", "target_page__slug", "anchor_text")[:MAX_ROWS])

    pages: dict[str, BrainPage] = {}
    for row in links:
        pages[row.source_page.slug] = row.source_page
        pages[row.target_page.slug] = row.target_page
    if focus is not None:
        pages[focus.slug] = focus

    by_type: dict[str, list[str]] = {}
    for slug, page in pages.items():
        if focus is not None and slug == focus.slug:
            continue
        by_type.setdefault(page.page_type, []).append(slug)
    grouped = {t: sorted(m) for t, m in by_type.items() if len(m) > group_threshold}
    member_of = {s: t for t, members in grouped.items() for s in members}

    def ref(slug: str) -> str:
        return f"group:{member_of[slug]}" if slug in member_of else slug

    nodes = [_node(p) for s, p in sorted(pages.items()) if s not in member_of]
    nodes += [
        {"kind": "group", "id": f"group:{t}", "page_type": t, "count": len(m), "members": m}
        for t, m in sorted(grouped.items())
    ]
    edges: dict[tuple[str, str], int] = {}
    predicates: dict[tuple[str, str], set[str]] = {}
    for row in links:
        key = (ref(row.source_page.slug), ref(row.target_page.slug))
        if key[0] != key[1]:
            edges[key] = edges.get(key, 0) + 1
            if _names_predicate(row, now):
                predicates.setdefault(key, set()).add(row.predicate)
    return {
        "nodes": nodes,
        "edges": [
            {
                "source": s,
                "target": t,
                "count": c,
                **({"predicates": sorted(predicates[(s, t)])} if (s, t) in predicates else {}),
            }
            for (s, t), c in sorted(edges.items())
        ],
        "grouped": bool(grouped),
    }

