"""Read-only Obsidian-style export of the governed wiki (OKL Slice 8b-1).

A bulk read is an exfiltration path, so every control lives here: organization
admins only (the view enforces it), the wiki's own authorization (org scope,
active projections, current revisions, not invalidated or tombstoned) plus the
access-grant rule per claim, a per-organization rate limit, hard page and byte
caps that fail loud with per-kind counts of the pages the caller can read,
and exactly one ``wiki_export`` receipt per export carrying the
``export_hash`` of the shipped bytes. There is no import, no sync and no
attachment: the zip is a read-only copy, and edits made outside the product
never come back.

The zip layout mirrors the agent filesystem mount::

    _export.json
    Brain/index.md
    Brain/{kind directory}/{subject_slug}.md

Page files are OKF v0.2 concept documents (see
``docs/contracts/organization-knowledge/adr-okf-interchange-envelope.md``):
frontmatter carries the required ``type`` (§11.2), the human keys, and
scan-safe ``sources`` refs (§5.1); ``Brain/index.md`` carries no frontmatter
at all (§8) and the root manifest declares ``okf_version`` (§12). OKF's
ISO-datetime optional fields stay out of every exported byte behind the
vocabulary wall.

The four governed kinds (``concept``, ``entity``, ``playbook``,
``motion_brief``) plus the living-article kind (``article``, Slice 8b-2) are
exported here. Governed page bodies are rendered by
:func:`organization_knowledge.agent_fs.render_wiki_page` with
``audience="human"`` — the same ``wiki_page`` data the agent renderer reads,
in the vocabulary of ``docs/brain-wiki-vocabulary.md``. Article bodies are
authored markdown and ship exactly as saved; only their ``[[wiki links]]``
are rewritten, and only when the target page is in the zip.

Page enumeration reads the snapshot node table directly (receipt-free) and
keeps only the nodes the caller's access grants allow to read — the same
readable view the wiki index applies to the organization-wide snapshot. Each
page is then assembled through ``wiki_page(..., record_receipt=False)``,
which applies the access-grant rule at the source, so the single receipt
below is the only receipt an export writes. Articles carry no per-article
access grants — every organization member can read every current article —
so they are enumerated from the article substrate's own active set (the same
helpers the article read boundary applies) instead of the snapshot, and an
admin export contains every current article.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import time
import zipfile
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from typing import IO, Any, Iterator, Mapping

from django.db import transaction
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias

from .agent_fs import (
    _human_plain_date as _plain_date,
    _human_yaml_frontmatter as _frontmatter_lines,
    kind_directory,
    render_wiki_page,
)
from .lifecycle import _record_result
from .models import (
    KnowledgeAccessReceipt,
    KnowledgeGraphNode,
)
from .services import (
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _request_hash,
    _validate_context,
)
from .wiki import (
    _has_hidden_projections,
    _readable_snapshot_view,
    _require_snapshot,
    _snapshot_as_of,
    _subject_slug_map,
    subject_slug_for,
    wiki_page,
)
from .wiki_articles import (
    ARTICLE_KEY_PREFIX,
    _WIKI_LINK_RE,
    _WHITESPACE_RE,
    _active_article_map,
    _current_revision,
    _hidden_slugs,
    _is_subject_key,
    article_subject_key,
    canonical_slug,
    page_slug,
)

#: Governed kinds in this slice.
GOVERNED_EXPORT_KINDS: tuple[str, ...] = (
    "concept",
    "entity",
    "playbook",
    "motion_brief",
)

#: The living-article kind (Slice 8b-2). Articles join the governed kinds as a
#: value of the same ``kinds`` parameter; they are enumerated from the article
#: substrate instead of the snapshot and carry no per-article access grants.
ARTICLE_EXPORT_KIND = "article"

#: Every valid ``kinds`` value, in canonical order — also the default.
EXPORT_KINDS: tuple[str, ...] = GOVERNED_EXPORT_KINDS + (ARTICLE_EXPORT_KIND,)

#: Bounds (PRD Section 5.3). Each is a hard fail-loud cap, never a silent cut.
EXPORT_MAX_PAGES = 5_000
EXPORT_MAX_BYTES = 50 * 1024 * 1024
EXPORT_RATE_PER_HOUR = 6

#: Receipt operation label for one export (also the rate-limit counter).
EXPORT_OPERATION = "wiki_export"

#: The OKF version this export profile conforms to (pinned by the OKF ADR).
OKF_VERSION = "0.2"

#: Reserved OKF filenames that are not concept documents (§3.1).
_OKF_RESERVED_FILENAMES = frozenset({"index.md", "log.md"})

#: Zip layout.
EXPORT_ROOT = "Brain"
EXPORT_MANIFEST_NAME = "_export.json"
EXPORT_INDEX_PATH = f"{EXPORT_ROOT}/index.md"
#: Fixed zip entry timestamps keep the bytes of two exports of unchanged data
#: identical; :attr:`WikiExportResult.export_hash` covers content anyway.
_FIXED_ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
#: Zip entries spill from memory to disk past this many buffered bytes.
_SPOOL_MEMORY_LIMIT = 4 * 1024 * 1024
#: Streaming chunk size for the HTTP response.
_STREAM_CHUNK_BYTES = 64 * 1024

_KIND_ORDER = {kind: index for index, kind in enumerate(EXPORT_KINDS)}


class WikiExportLimitError(KnowledgeServiceError):
    """413: the request exceeds a hard export bound; nothing was exported.

    ``limit`` names the bound (``pages`` or ``bytes``) and ``per_kind_counts``
    carries the caller-readable page count per governed kind, so the message
    can tell the caller how to narrow ``kinds`` without revealing how many
    restricted subjects exist.
    """

    def __init__(self, message: str, *, limit: str, per_kind_counts: Mapping[str, int]):
        super().__init__(message)
        self.limit = str(limit)
        self.per_kind_counts = dict(per_kind_counts)


class WikiExportRateLimited(KnowledgeServiceError):
    """429: the organization reached ``EXPORT_RATE_PER_HOUR`` within the hour.

    ``per_kind_counts`` is the caller's readable page count, so a rate
    refusal never names how many restricted subjects exist.
    """

    def __init__(self, message: str, *, per_kind_counts: Mapping[str, int]):
        super().__init__(message)
        self.per_kind_counts = dict(per_kind_counts)


class WikiExportIntegrityError(KnowledgeServiceError):
    """A page enumerated as readable then failed to read.

    A governed node whose ``wiki_page`` read reports ``KnowledgeNotFound``, or
    an article whose current revision does not read back:

    The readable view and the page read disagree — a bug or a race (the
    snapshot changed under the export) — so the whole export is refused: no
    partial zip, no receipt, no silent skip of the missing page.
    """


@dataclass(frozen=True)
class WikiExportResult:
    """One built export: a spooled zip plus its audited metadata.

    ``spool`` is an open ``SpooledTemporaryFile`` positioned at the start of
    the zip; the caller streams it with :meth:`stream_chunks` (which closes
    the spool when exhausted) or reads and closes it explicitly. Memory stays
    flat: the zip is never buffered whole in memory.
    """

    spool: IO[bytes]
    zip_bytes: int
    page_count: int
    byte_count: int
    per_kind_counts: Mapping[str, int]
    export_hash: str
    paths: tuple[str, ...] = ()

    def read(self) -> bytes:
        """Whole zip bytes (tests and small exports only)."""

        self.spool.seek(0)
        return self.spool.read()

    def close(self) -> None:
        """Release the spooled file when the caller does not stream it."""

        self.spool.close()

    def stream_chunks(self, chunk_size: int = _STREAM_CHUNK_BYTES) -> Iterator[bytes]:
        """Yield the zip in bounded chunks and close the spool at the end."""

        try:
            self.spool.seek(0)
            while True:
                chunk = self.spool.read(chunk_size)
                if not chunk:
                    break
                yield chunk
        finally:
            self.spool.close()


def selected_export_kinds(value: Any) -> tuple[str, ...]:
    """Validate the optional ``kinds`` request value into canonical order.

    ``None`` (or an empty body) selects every export kind: the four governed
    kinds plus ``article``. An empty list or an unknown kind fails loud as a
    plain ``KnowledgeServiceError`` (HTTP 400).
    """

    if value is None:
        return EXPORT_KINDS
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise KnowledgeServiceError(
            "kinds must be a list of export kinds: " + ", ".join(EXPORT_KINDS)
        )
    requested = {str(item or "").strip() for item in value}
    if not requested:
        raise KnowledgeServiceError(
            "kinds must name at least one export kind: " + ", ".join(EXPORT_KINDS)
        )
    unknown = sorted(requested - set(EXPORT_KINDS))
    if unknown:
        raise KnowledgeServiceError(
            "unknown export kind(s): "
            + ", ".join(unknown)
            + "; choose from "
            + ", ".join(EXPORT_KINDS)
        )
    return tuple(kind for kind in EXPORT_KINDS if kind in requested)


def build_wiki_export(
    context: KnowledgeRequestContext,
    *,
    kinds: Any = None,
) -> WikiExportResult:
    """Build one organization's read-only Brain export zip.

    Raises :class:`WikiExportRateLimited` (HTTP 429) when the organization
    already exported ``EXPORT_RATE_PER_HOUR`` times in the last hour, and
    :class:`WikiExportLimitError` (HTTP 413) over the page or byte cap — both
    before any zip is returned, never as a partial file.
    """

    _validate_context(context, write=False)
    selected = selected_export_kinds(kinds)
    started = time.monotonic()
    governed_kinds = tuple(kind for kind in selected if kind != ARTICLE_EXPORT_KIND)
    # Articles are assembled from current revision bodies, never from the
    # snapshot, so an article-only export works without a snapshot existing.
    snapshot = _require_snapshot(context) if governed_kinds else None
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        nodes = (
            _governed_nodes(context, snapshot=snapshot, kinds=governed_kinds, using=knowledge_alias)
            if snapshot is not None
            else []
        )
        article_objects = (
            _readable_article_objects(context) if ARTICLE_EXPORT_KIND in selected else []
        )
        per_kind_counts: dict[str, int] = dict(Counter(node.node_kind for node in nodes))
        if article_objects:
            per_kind_counts[ARTICLE_EXPORT_KIND] = len(article_objects)
        _check_rate_limit(context, per_kind_counts=per_kind_counts, using=knowledge_alias)
        if len(nodes) + len(article_objects) > EXPORT_MAX_PAGES:
            raise WikiExportLimitError(
                f"export has {len(nodes) + len(article_objects)} pages, over the "
                f"{EXPORT_MAX_PAGES}-page cap; narrow kinds to export a smaller slice",
                limit="pages",
                per_kind_counts=per_kind_counts,
            )
        slug_map = _subject_slug_map(context, snapshot) if snapshot is not None else {}
        pages = _authorized_pages(
            context,
            nodes=nodes,
            slug_map=slug_map,
        )
        articles = _article_pages(context, objects=article_objects)
        result = _build_zip(
            context,
            pages=pages,
            articles=articles,
            kinds=selected,
            per_kind_counts=per_kind_counts,
            index_as_of=_index_as_of(snapshot=snapshot, articles=articles),
        )
        _record_export_receipt(
            context,
            started=started,
            kinds=selected,
            result=result,
        )
    return result


def _check_rate_limit(
    context: KnowledgeRequestContext,
    *,
    per_kind_counts: Mapping[str, int],
    using: str,
) -> None:
    """One organization may export ``EXPORT_RATE_PER_HOUR`` times per hour.

    The counter is existing ``wiki_export`` receipt rows (no new table); only
    successful exports write receipts, so a refused request never spends the
    allowance. ``per_kind_counts`` is the caller's readable page count, so the
    refusal never names how many restricted subjects exist.
    """

    cutoff = timezone.now() - timedelta(hours=1)
    recent = (
        KnowledgeAccessReceipt.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            operation=EXPORT_OPERATION,
            created_at__gte=cutoff,
        )
        .count()
    )
    if recent >= EXPORT_RATE_PER_HOUR:
        raise WikiExportRateLimited(
            f"this organization exported {recent} times in the last hour, at its "
            f"{EXPORT_RATE_PER_HOUR}-per-hour limit; try again within the hour or narrow "
            "kinds to a smaller slice",
            per_kind_counts=per_kind_counts,
        )


def _governed_nodes(
    context: KnowledgeRequestContext,
    *,
    snapshot,
    kinds: tuple[str, ...],
    using: str,
) -> list[Any]:
    """Snapshot nodes of the governed kinds this caller can read, in order.

    The snapshot is built organization-wide, so enumeration applies the
    wiki's own grant rule before any page is assembled: a node absent from
    the readable view has no claim the caller's grants cover, so it is
    neither exported, counted nor read. Callers holding every grant keep the
    whole snapshot. See :func:`organization_knowledge.wiki.wiki_index` for
    the same filter over the interactive index.
    """

    nodes = list(
        KnowledgeGraphNode.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            snapshot_id=snapshot.id,
            node_kind__in=kinds,
        )
        .order_by("node_kind", "subject_key", "id")
    )
    if not _has_hidden_projections(context, using=using):
        return nodes
    readable_counts, _names = _readable_snapshot_view(context, using=using, snapshot=snapshot)
    return [node for node in nodes if node.id in readable_counts]


@dataclass(frozen=True)
class _ExportPage:
    """One kept page: node identity plus the authorized ``wiki_page`` data."""

    node: Any
    slug: str
    page: Mapping[str, Any]


def _authorized_pages(
    context: KnowledgeRequestContext,
    *,
    nodes: list[Any],
    slug_map: Mapping[str, str],
) -> list[_ExportPage]:
    """Assemble the readable nodes' pages through ``wiki_page``.

    Enumeration already dropped every subject the caller cannot read (a
    fully restricted entity or concept is absent before this pass), and
    ``wiki_page`` applies the access-grant rule at the source: claims,
    freshness, unknowns, invalidations and relationships all derive from the
    caller's granted projections only, so no derived field carries a hidden
    claim's trace. A node enumerated as readable whose ``wiki_page`` then
    reports ``KnowledgeNotFound`` contradicts the readable view — a bug or a
    race — and fails the whole export loudly instead of shipping a partial
    zip.
    """

    pages: list[_ExportPage] = []
    for node in nodes:
        slug = slug_map.get(node.subject_key) or subject_slug_for(
            node.subject_key, node.display_name
        )
        try:
            page = wiki_page(context, subject_key=node.subject_key, record_receipt=False)
        except KnowledgeNotFound as exc:
            raise WikiExportIntegrityError(
                f"snapshot node {node.subject_key!r} was readable at enumeration but "
                f"its wiki page reports not found: {exc}"
            ) from exc
        pages.append(_ExportPage(node=node, slug=slug, page=page))
    return pages


def _readable_article_objects(context: KnowledgeRequestContext) -> list[Any]:
    """Active, current, non-retired article objects, in slug order.

    Articles carry no per-article access grants, so the readable set is exactly
    the article substrate's active-minus-hidden set — the same helpers the
    article read boundary applies (:func:`wiki_articles._active_article_map`
    and :func:`wiki_articles._hidden_slugs`), reused here rather than
    re-implemented. An admin export therefore contains every current article.
    """

    active = _active_article_map(context.organization_id)
    hidden = _hidden_slugs(context.organization_id)
    return [obj for slug, obj in sorted(active.items()) if slug not in hidden]


@dataclass(frozen=True)
class _ExportArticle:
    """One kept article: identity plus its current revision's authored body.

    ``source_slug`` is the article's URL slug (its ``source_ref``); ``slug`` is
    the export file slug under ``wiki-subject-slugs.v1`` (the article
    namespace stays bare unless it shadows a reserved kind prefix).
    """

    source_slug: str
    slug: str
    title: str
    body: str
    as_of: str


def _article_pages(
    context: KnowledgeRequestContext,
    *,
    objects: list[Any],
) -> list[_ExportArticle]:
    """Read each enumerated article's current revision through the article
    substrate's own revision helper.

    An article enumerated as readable whose current revision then does not
    read back (missing row, or a payload without the title and body the save
    path always writes) contradicts the readable view — a bug or a race — and
    fails the whole export loudly instead of shipping a partial zip,
    mirroring the governed-page rule above.
    """

    pages: list[_ExportArticle] = []
    for obj in objects:
        revision = _current_revision(obj)
        payload = (
            revision.payload
            if revision is not None and isinstance(revision.payload, Mapping)
            else None
        )
        title = str(payload.get("title") or "") if payload is not None else ""
        body = str(payload.get("body") or "") if payload is not None else ""
        if payload is None or not title or not body:
            raise WikiExportIntegrityError(
                f"article {str(obj.source_ref)!r} was readable at enumeration but its "
                "current revision did not read back"
            )
        pages.append(
            _ExportArticle(
                source_slug=str(obj.source_ref),
                slug=subject_slug_for(article_subject_key(str(obj.source_ref)), title),
                title=title,
                body=body,
                as_of=revision.observed_at.date().isoformat(),
            )
        )
    return pages


def _index_as_of(*, snapshot: Any, articles: list[_ExportArticle]) -> str:
    """The index's as-of date: the snapshot's when governed pages are in the
    export, otherwise the newest article save (or empty for an empty export)."""

    if snapshot is not None:
        return _snapshot_as_of(snapshot)
    if articles:
        return max(article.as_of for article in articles)
    return ""


def _render_index(
    *,
    entries: list[tuple[str, str, str]],
    kinds: tuple[str, ...],
    index_as_of: str,
) -> str:
    """The zip's ``Brain/index.md``: one link per exported page, grouped.

    ``entries`` are ``(slug, kind, display name)`` triples for every exported
    page, governed and article alike. The index carries no frontmatter at all
    (OKF §8: index files are not concept documents), so it starts at its
    first heading; the bundle's ``okf_version`` declaration lives at the root
    manifest instead.
    """

    lines: list[str] = ["# Index", ""]
    date_text = _plain_date(index_as_of)
    if date_text:
        lines.append(f"{len(entries)} pages current as of {date_text}.")
    else:
        lines.append(f"{len(entries)} pages.")
    for kind in kinds:
        group = [entry for entry in entries if entry[1] == kind]
        if not group:
            continue
        lines.extend(["", f"## {_index_group_title(kind)}"])
        for slug, _kind, name in group:
            lines.append(f"- [[{slug}|{name}]]")
    return "\n".join(lines) + "\n"


def _index_group_title(kind: str) -> str:
    return {
        "concept": "Concepts",
        "entity": "Entities",
        "playbook": "Playbooks",
        "article": "Articles",
    }.get(kind, "Motion briefs")


def _today_plain() -> str:
    """The export day as a plain date (the manifest's ``exported_at``)."""

    now = timezone.now()
    return f"{now:%B} {now.day}, {now.year}"


def _governed_name_slug_map(pages: list[_ExportPage]) -> dict[str, str]:
    """Display-name and key-tail slugs of the kept governed pages -> file slug.

    Mirrors the article boundary's snapshot-subject mapping
    (:func:`wiki_articles._snapshot_subject_keys`), bounded to the pages in
    this export so an article link can only ever resolve to a page the caller
    can read — a restricted subject is never named, not even as a link target.
    """

    mapping: dict[str, str] = {}
    for entry in sorted(pages, key=lambda page: page.node.subject_key):
        forms = (
            str(entry.node.subject_key).rsplit(":", 1)[-1],
            str(entry.node.display_name or ""),
        )
        for form in forms:
            slug = canonical_slug(form)
            if slug and slug not in mapping:
                mapping[slug] = entry.slug
    return mapping


def _resolve_export_link_slug(
    target_title: str,
    *,
    articles_by_source_slug: Mapping[str, _ExportArticle],
    slug_by_subject_key: Mapping[str, str],
    slug_by_name_slug: Mapping[str, str],
) -> str:
    """File slug of the export page a typed link addresses, or "" when absent.

    Same one-slug rule and resolution order as the article read boundary
    (:func:`wiki_articles._resolve_link_target`): a typed subject key first,
    then the active article at the canonical slug, then a governed page whose
    display-name or subject-key-tail slug matches. Bounded to pages in this
    export, so a link whose target is absent (not written yet, retired, or
    not readable under the caller's grants) resolves to nothing and the link
    is not emitted.
    """

    text = str(target_title or "").strip()
    if _is_subject_key(text):
        if text.lower().startswith(ARTICLE_KEY_PREFIX):
            article = articles_by_source_slug.get(page_slug(text))
            return article.slug if article is not None else ""
        return slug_by_subject_key.get(text, "")
    canonical = canonical_slug(text)
    article = articles_by_source_slug.get(canonical)
    if article is not None:
        return article.slug
    return slug_by_name_slug.get(canonical, "")


def _convert_article_links(
    body: str,
    *,
    articles_by_source_slug: Mapping[str, _ExportArticle],
    slug_by_subject_key: Mapping[str, str],
    slug_by_name_slug: Mapping[str, str],
) -> str:
    """Rewrite a body's ``[[wiki links]]`` to export-file links.

    The product's own ``[[Target]]`` / ``[[Target|Alias]]`` syntax is the same
    one-slug rule the article boundary parses, so each link whose target page
    is in this export becomes ``[[slug|visible text]]`` — the visible text the
    reader sees is unchanged. A target not in the export keeps its visible
    text as plain text, so no link points outside the zip. Everything else in
    the authored body is preserved byte for byte.
    """

    out: list[str] = []
    last = 0
    for match in _WIKI_LINK_RE.finditer(body):
        out.append(body[last : match.start()])
        target_title = _WHITESPACE_RE.sub(" ", match.group(1)).strip()
        alias = _WHITESPACE_RE.sub(" ", match.group(2) or "").strip()
        visible = alias or target_title
        slug = _resolve_export_link_slug(
            target_title,
            articles_by_source_slug=articles_by_source_slug,
            slug_by_subject_key=slug_by_subject_key,
            slug_by_name_slug=slug_by_name_slug,
        )
        out.append(f"[[{slug}|{visible}]]" if slug else visible)
        last = match.end()
    out.append(body[last:])
    return "".join(out)


def _render_article_file(
    article: _ExportArticle,
    *,
    articles_by_source_slug: Mapping[str, _ExportArticle],
    slug_by_subject_key: Mapping[str, str],
    slug_by_name_slug: Mapping[str, str],
) -> str:
    """One article file: YAML frontmatter plus the body exactly as saved.

    Authored text is never rewritten — only the body's ``[[wiki links]]`` are
    converted, and only when their target page is in the zip. The frontmatter
    follows the export's generated-wording rules and the OKF envelope (the
    required ``type`` plus an empty ``sources`` list); ``source_count`` is 0
    because authored text cites no sources.
    """

    lines: list[str] = []
    lines.extend(
        _frontmatter_lines(
            title=article.title,
            kind=ARTICLE_EXPORT_KIND,
            subject_slug=article.slug,
            as_of=article.as_of,
            source_count=0,
        )
    )
    body = _convert_article_links(
        article.body,
        articles_by_source_slug=articles_by_source_slug,
        slug_by_subject_key=slug_by_subject_key,
        slug_by_name_slug=slug_by_name_slug,
    )
    lines.extend(["", body])
    return "\n".join(lines)


def _build_zip(
    context: KnowledgeRequestContext,
    *,
    pages: list[_ExportPage],
    articles: list[_ExportArticle],
    kinds: tuple[str, ...],
    per_kind_counts: Mapping[str, int],
    index_as_of: str,
) -> WikiExportResult:
    """Write the export zip into a spooled temp file, honoring the byte cap."""

    known_slugs = frozenset(entry.slug for entry in pages)
    slug_by_display_name: dict[str, str] = {}
    display_names_by_slug: dict[str, str] = {}
    name_counts: Counter[str] = Counter()
    for entry in pages:
        name = str(
            dict(entry.page.get("identity") or {}).get("display_name")
            or entry.node.display_name
            or ""
        ).strip()
        name_counts[name] += 1
        display_names_by_slug.setdefault(entry.slug, name)
    for entry in pages:
        name = str(
            dict(entry.page.get("identity") or {}).get("display_name")
            or entry.node.display_name
            or ""
        ).strip()
        if name and name_counts[name] == 1:
            slug_by_display_name[name] = entry.slug

    ordered = sorted(
        pages,
        key=lambda entry: (_KIND_ORDER.get(str(entry.page.get("kind")), 99), entry.slug),
    )
    # Article link resolution is bounded to the pages in this export: an
    # article target, a readable governed subject key, or a readable governed
    # page's name slug. Anything else keeps its visible text as plain text.
    articles_by_source_slug = {article.source_slug: article for article in articles}
    slug_by_subject_key = {entry.node.subject_key: entry.slug for entry in ordered}
    slug_by_name_slug = _governed_name_slug_map(ordered)
    ordered_articles = sorted(articles, key=lambda article: article.slug)
    hash_parts: list[tuple[str, str]] = []
    byte_count = 0
    kept_per_kind: Counter[str] = Counter()
    spool: IO[bytes] = tempfile.SpooledTemporaryFile(
        max_size=_SPOOL_MEMORY_LIMIT, prefix="brain-export-", suffix=".zip"
    )
    try:
        with zipfile.ZipFile(spool, "w", zipfile.ZIP_DEFLATED) as bundle:
            seen_paths: set[str] = set()

            def write_entry(path: str, content: bytes, *, hashed: bool = True) -> None:
                if path in seen_paths:
                    raise KnowledgeServiceError(
                        f"export path collision: {path!r} (slug pass must be unique)"
                    )
                seen_paths.add(path)
                info = zipfile.ZipInfo(filename=path, date_time=_FIXED_ZIP_TIMESTAMP)
                info.compress_type = zipfile.ZIP_DEFLATED
                bundle.writestr(info, content)
                if hashed:
                    hash_parts.append((path, hashlib.sha256(content).hexdigest()))

            for entry in ordered:
                kind = str(entry.page.get("kind") or "")
                markdown = render_wiki_page(
                    entry.page,
                    audience="human",
                    slug_by_display_name=slug_by_display_name,
                    display_names_by_slug=display_names_by_slug,
                    known_slugs=known_slugs,
                )
                content = markdown.encode("utf-8")
                byte_count += len(content)
                if byte_count > EXPORT_MAX_BYTES:
                    raise WikiExportLimitError(
                        f"export exceeds the {EXPORT_MAX_BYTES // (1024 * 1024)} MiB cap "
                        f"after {sum(kept_per_kind.values())} pages; narrow kinds to "
                        "export a smaller slice",
                        limit="bytes",
                        per_kind_counts=per_kind_counts,
                    )
                path = f"{EXPORT_ROOT}/{kind_directory(kind)}/{entry.slug}.md"
                write_entry(path, content)
                kept_per_kind[kind] += 1

            for article in ordered_articles:
                markdown = _render_article_file(
                    article,
                    articles_by_source_slug=articles_by_source_slug,
                    slug_by_subject_key=slug_by_subject_key,
                    slug_by_name_slug=slug_by_name_slug,
                )
                content = markdown.encode("utf-8")
                byte_count += len(content)
                if byte_count > EXPORT_MAX_BYTES:
                    raise WikiExportLimitError(
                        f"export exceeds the {EXPORT_MAX_BYTES // (1024 * 1024)} MiB cap "
                        f"after {sum(kept_per_kind.values())} pages; narrow kinds to "
                        "export a smaller slice",
                        limit="bytes",
                        per_kind_counts=per_kind_counts,
                    )
                path = f"{EXPORT_ROOT}/{kind_directory(ARTICLE_EXPORT_KIND)}/{article.slug}.md"
                write_entry(path, content)
                kept_per_kind[ARTICLE_EXPORT_KIND] += 1

            index_entries = [
                (
                    entry.slug,
                    str(entry.page.get("kind") or ""),
                    str(
                        dict(entry.page.get("identity") or {}).get("display_name")
                        or entry.node.display_name
                        or entry.slug
                    ),
                )
                for entry in ordered
            ]
            index_entries.extend(
                (article.slug, ARTICLE_EXPORT_KIND, article.title) for article in ordered_articles
            )
            index_content = _render_index(
                entries=index_entries,
                kinds=kinds,
                index_as_of=index_as_of,
            ).encode("utf-8")
            byte_count += len(index_content)
            write_entry(EXPORT_INDEX_PATH, index_content)

            export_hash = _export_hash(hash_parts)
            manifest = {
                "byte_count": byte_count,
                "export_hash": export_hash,
                "exported_at": _today_plain(),
                "kinds": list(kinds),
                "okf_version": OKF_VERSION,
                "page_count": len(ordered) + len(ordered_articles),
                "per_kind_counts": dict(sorted(kept_per_kind.items())),
            }
            manifest_content = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode(
                "utf-8"
            )
            byte_count += len(manifest_content)
            if byte_count > EXPORT_MAX_BYTES:
                raise WikiExportLimitError(
                    f"export exceeds the {EXPORT_MAX_BYTES // (1024 * 1024)} MiB cap; "
                    "narrow kinds to export a smaller slice",
                    limit="bytes",
                    per_kind_counts=per_kind_counts,
                )
            write_entry(EXPORT_MANIFEST_NAME, manifest_content, hashed=False)
        zip_bytes = spool.tell()
        spool.seek(0)
    except BaseException:
        spool.close()
        raise
    return WikiExportResult(
        spool=spool,
        zip_bytes=zip_bytes,
        page_count=len(ordered) + len(ordered_articles),
        byte_count=byte_count,
        per_kind_counts=dict(sorted(kept_per_kind.items())),
        export_hash=export_hash,
        paths=tuple(path for path, _ in sorted(hash_parts)),
    )


def _export_hash(hash_parts: list[tuple[str, str]]) -> str:
    """sha256 over the sorted zip paths and their content hashes.

    The manifest is excluded: it carries ``exported_at`` and would make the
    hash unstable across two exports of unchanged data.
    """

    digest = hashlib.sha256()
    for path, content_hash in sorted(hash_parts):
        digest.update(f"{path}:{content_hash}\n".encode("utf-8"))
    return digest.hexdigest()


def _is_sha256_hex(value: str) -> bool:
    return len(value) == 64 and all(char in "0123456789abcdef" for char in value)


def _okf_frontmatter_split(
    path: str, text: str, errors: list[str]
) -> tuple[list[str], list[str]] | None:
    """Split one page file into its frontmatter lines and body lines."""

    lines = text.splitlines()
    if not lines or lines[0] != "---":
        errors.append(f"§11.1 frontmatter: {path} has no frontmatter block")
        return None
    try:
        close = lines.index("---", 1)
    except ValueError:
        errors.append(f"§11.1 frontmatter: {path} frontmatter block is never closed")
        return None
    return lines[1:close], lines[close + 1 :]


def _okf_sources_errors(
    path: str,
    *,
    kind: Any,
    sources: Any,
    body: list[str],
    errors: list[str],
) -> None:
    """§5.1 resolvable-sources rule for one page's frontmatter and body."""

    if not isinstance(sources, list):
        errors.append(f"§5.1 sources: {path} has no sources list")
        return
    line_contents = [
        line.strip()[len("- Source: ") :]
        for line in body
        if line.strip().startswith("- Source: ")
    ]
    expected_hashes: dict[str, str] = {}
    for content in line_contents:
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        expected_hashes.setdefault(digest, content)
    seen_hashes: set[str] = set()
    for position, entry in enumerate(sources, start=1):
        if not isinstance(entry, Mapping):
            errors.append(f"§5.1 sources: {path} entry {position} is not a mapping")
            continue
        if entry.get("id") != f"s{position}":
            errors.append(
                f"§5.1 sources: {path} entry {position} has id {entry.get('id')!r}, "
                f"expected 's{position}'"
            )
        resource = entry.get("resource")
        digest = (
            resource[len("sha256:") :]
            if isinstance(resource, str) and resource.startswith("sha256:")
            else ""
        )
        if not _is_sha256_hex(digest):
            errors.append(
                f"§5.1 sources: {path} entry {position} resource is not a sha256 "
                f"content hash: {resource!r}"
            )
            continue
        if digest in seen_hashes:
            errors.append(f"§5.1 sources: {path} entry {position} repeats an earlier source")
            continue
        seen_hashes.add(digest)
        if digest not in expected_hashes:
            errors.append(
                f"§5.1 sources: {path} entry {position} does not resolve to a rendered "
                "Source line"
            )
    if str(kind or "") == "article":
        # Authored bodies are shipped byte-for-byte (only ``[[wiki links]]``
        # convert), so their prose is not parsed for source lines; an article's
        # ``sources`` list is empty by construction and already checked above.
        return
    for digest, content in expected_hashes.items():
        if digest not in seen_hashes:
            errors.append(
                f"§5.1 sources: {path} rendered Source line {content!r} has no sources entry"
            )


def okf_conformance_errors(files: Mapping[str, bytes]) -> list[str]:
    """OKF v0.2 conformance verdict for one exported bundle's bytes.

    Returns one line per violation (an empty list means conformant). The
    checked-in conformance tests run this over real export output; it is
    read-only over already-built bytes and never touches the database.
    Rules (the §11 conformance list as this export profile applies it):

    - §11.1 / §11.2: every non-reserved ``.md`` file opens with a parseable
      YAML frontmatter block containing a non-empty ``type``.
    - §8 (this profile is deliberately stricter than the §12 index
      exception): every ``index.md`` carries no frontmatter at all.
    - §12 root pin: the bundle root manifest ``_export.json`` declares
      ``okf_version: "0.2"``.
    - §5.1 resolvable sources: every renderer-owned page's ``sources``
      entries are dense ``s1..sn`` refs whose ``resource`` is a ``sha256:``
      content hash recomputing from the page's rendered ``Source:`` lines —
      each entry resolves to a line and each line to an entry. Article
      bodies are authored bytes and are not parsed for source lines.

    Parsing frontmatter needs a YAML reader, so PyYAML is imported lazily
    here: the export generation path stays dependency-free (it emits
    JSON-scalar YAML on purpose).
    """

    import yaml

    errors: list[str] = []
    manifest_raw = files.get(EXPORT_MANIFEST_NAME)
    if manifest_raw is None:
        errors.append(f"root: bundle root manifest {EXPORT_MANIFEST_NAME} is missing")
    else:
        try:
            manifest = json.loads(manifest_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(f"root: {EXPORT_MANIFEST_NAME} is not parseable JSON: {exc}")
        else:
            if manifest.get("okf_version") != OKF_VERSION:
                errors.append(
                    f"root: {EXPORT_MANIFEST_NAME} must declare okf_version {OKF_VERSION!r}, "
                    f"got {manifest.get('okf_version')!r}"
                )
    for path in sorted(name for name in files if name.endswith(".md")):
        base = path.rsplit("/", 1)[-1]
        try:
            text = files[path].decode("utf-8")
        except UnicodeDecodeError as exc:
            errors.append(f"§11.1 frontmatter: {path} is not UTF-8: {exc}")
            continue
        if base in _OKF_RESERVED_FILENAMES:
            if text.startswith("---\n"):
                errors.append(f"§8 index: {path} must carry no frontmatter")
            continue
        split = _okf_frontmatter_split(path, text, errors)
        if split is None:
            continue
        block, body = split
        try:
            meta = yaml.safe_load("\n".join(block))
        except yaml.YAMLError as exc:
            errors.append(f"§11.1 frontmatter: {path} does not parse as YAML: {exc}")
            continue
        if not isinstance(meta, dict):
            errors.append(f"§11.1 frontmatter: {path} frontmatter is not a mapping")
            continue
        type_value = meta.get("type")
        if not isinstance(type_value, str) or not type_value.strip():
            errors.append(f"§11.2 type: {path} has no non-empty type")
        _okf_sources_errors(
            path,
            kind=meta.get("kind"),
            sources=meta.get("sources"),
            body=body,
            errors=errors,
        )
    return errors


def _record_export_receipt(
    context: KnowledgeRequestContext,
    *,
    started: float,
    kinds: tuple[str, ...],
    result: WikiExportResult,
) -> None:
    """Write the single ``wiki_export`` receipt for one whole export."""

    payload = {
        "byte_count": result.byte_count,
        "export_hash": result.export_hash,
        "kinds": list(kinds),
        "page_count": result.page_count,
        "per_kind_counts": dict(result.per_kind_counts),
        "zip_bytes": result.zip_bytes,
    }
    _record_result(
        context,
        operation=EXPORT_OPERATION,
        request_hash=_request_hash(EXPORT_OPERATION, tuple(kinds), result.export_hash),
        result=payload,
        started=started,
        object_count=result.page_count,
        metadata={
            "export_hash": result.export_hash,
            "rate_limit_per_hour": EXPORT_RATE_PER_HOUR,
        },
    )


__all__ = [
    "ARTICLE_EXPORT_KIND",
    "EXPORT_KINDS",
    "EXPORT_MANIFEST_NAME",
    "EXPORT_MAX_BYTES",
    "EXPORT_MAX_PAGES",
    "EXPORT_OPERATION",
    "EXPORT_RATE_PER_HOUR",
    "EXPORT_ROOT",
    "GOVERNED_EXPORT_KINDS",
    "OKF_VERSION",
    "WikiExportIntegrityError",
    "WikiExportLimitError",
    "WikiExportRateLimited",
    "WikiExportResult",
    "build_wiki_export",
    "okf_conformance_errors",
    "selected_export_kinds",
]
