"""Read-only deepagents filesystem mount of the accepted knowledge wiki.

One shared book, two windows: the human Wiki tab and this filesystem see the
same accepted rows. The EXISTING wiki API response shapes are the contract
(:mod:`organization_knowledge.wiki`); claim reads retain that contract. Explicit selected authored documents use the
separate typed policy in article_context and are never indexed as accepted facts.
``read`` renders the existing ``wiki_page`` JSON to deterministic markdown at
read time, ``ls`` lists the ``wiki_index``, and ``grep``/``glob`` run bounded
queries over the same accepted-only index and pages. There is no LLM, no new
store, no copies, and no sync: the tree is a rendering of accepted rows.

The tree per organization (backend constructed org-bound)::

    /wiki/{kind directory}/{subject_key encoding}.md

``subject_key`` survives the path exactly through
:func:`encode_subject_segment` / :func:`decode_subject_segment` (reversible,
single-segment, no lossy slugs). Kind directories are derived from the kinds
the index reports, by open pluralization rules — no closed whitelist — so
playbook/brief subjects appear automatically once in-flight slices land them
as data.

Writes are refused by construction: ``write``/``edit``/``upload_files``/
``delete`` and their async twins raise :class:`WikiWriteRefusedError` whose
message is the correction path (the wiki is accepted truth; corrections go to
the review queue through :func:`organization_knowledge.wiki.propose_correction`).
No knowledge row ever changes here.

Every ``read``/``ls``/``grep``/``glob`` emits a
:class:`~organization_knowledge.models.KnowledgeAccessReceipt` (existing
schema, new ``agent_fs_*`` operation labels) and charges the per-run
:class:`TraversalBudget`; exhaustion emits a budget receipt and fails closed
with :class:`AgentFsBudgetExhausted` (the 2.2 expand-budget pattern:
requested/enforced budgets plus consumption on the receipt).
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import re
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Callable, Iterator, Mapping, Sequence, TypeVar

from django.db import OperationalError, connections, transaction

from deepagents.backends.protocol import (
    BackendProtocol,
    DeleteResult,
    EditResult,
    FileDownloadResponse,
    FileInfo,
    FileUploadResponse,
    GlobResult,
    GrepMatch,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)
from deepagents.backends.utils import create_file_data, slice_read_response

from tenancy.connection_manager import current_tenant_db_alias

from . import live_wiki
from . import wiki as wiki_services
from .article_context import SelectedDocumentRequest, DocumentRead, read_selected_document
from .lifecycle import _record_result
from .models import KnowledgeAccessReceipt
from .services import (
    READ_PERMISSION,
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _request_hash,
)

#: The agent-visible mount root. ``CompositeBackend`` strips this prefix before
#: routing here and re-adds it on results, so every method accepts both the
#: full ``/wiki/...`` form and the mount-relative ``/...`` form and echoes the
#: namespace of its request.
WIKI_MOUNT = "/wiki"

#: Page files carry this suffix in the tree.
PAGE_SUFFIX = ".md"

#: Native Company Brain mount conventions (matches ``brain_links.BRAIN_KEY_PREFIX``
#: and ``brain_finder`` so DeepAgents ``read_file``/``ls``/``grep``/``glob`` open
#: accepted org-visible native ``BrainPage`` rows directly under ``/wiki/brain_pages/``).
NATIVE_BRAIN_KIND = "brain_page"
NATIVE_BRAIN_DIR = "brain_pages"
NATIVE_BRAIN_KEY_PREFIX = "brain:"
NATIVE_BRAIN_INDEX_KEY = "index"
_NATIVE_BRAIN_EXCLUDED_PAGE_TYPES = ("index", "outcome")

#: ASCII bytes kept literally in a path segment; every other byte of a
#: ``subject_key`` is percent-encoded, which makes the segment safe on any
#: filesystem and keeps the round-trip exact (see ``encode_subject_segment``).
_SAFE_SEGMENT_BYTES = frozenset(
    b"abcdefghijklmnopqrstuvwxyz"
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    b"0123456789"
    b":-._"
)

#: Index pages pulled per tree walk or search (each page is one wiki call).
AGENT_FS_INDEX_WALK_CEILING = 300

#: Rendered pages matched per ``grep`` call, before the traversal budget.
AGENT_FS_GREP_RENDER_CEILING = 20

#: Search deadline in seconds; checked before starting index and render work. When detected,
#: return partial results (``truncated=True``); database cleanup and already-started work may
#: finish later. Measured 2026-11-11 on a seeded 60-subject Brain: one grep with no match
#: rendered its 20 pages in 10.7 s from a snapshot and 59.9 s from the live rows (D22: about
#: 77 s of silence between two tool rows).
AGENT_FS_SEARCH_SECONDS = 5.0

#: Django's own savepoint statements. They pass the statement bound untouched, so a
#: cancelled statement can still roll back to its savepoint (an aborted transaction
#: refuses the ``set_config`` the bound would issue first).
_SAVEPOINT_SQL = re.compile(r'(?:SAVEPOINT|RELEASE SAVEPOINT|ROLLBACK TO SAVEPOINT) "[^";]+"')

_Step = TypeVar("_Step")

#: Operation labels on the existing KnowledgeAccessReceipt schema.
OP_READ = "agent_fs_read"
OP_LIST = "agent_fs_list"
OP_SEARCH = "agent_fs_search"
OP_BUDGET = "agent_fs_budget_exhausted"

#: Knowledge reader address of one accepted claim revision. The Knowledge
#: route owns the ``claim`` parameter, so the template lives here and the Aria
#: runtime imports it (one direction only). It is rendered on the claim's
#: bullet line, before any stored text, only from the claim row's own
#: ``revision_id`` (see :func:`_render_agent_page`).
CLAIM_READER_ADDRESS_TEMPLATE = "/command-center/knowledge?view=wiki&claim={revision_id}"

#: Additive read/grep receipt provenance convention (inside the existing
#: ``KnowledgeAccessReceipt.result_payload`` JSON; not a database schema).
WINDOW_PROVENANCE_SCHEMA = "agent_fs_window_provenance.v1"

#: What the provenance describes: the result this backend returned. The
#: filesystem middleware may clip it again before the model sees it, so this
#: is never a claim about model consumption.
DELIVERY_BOUNDARY_BACKEND_RESULT = "filesystem_backend_result"

DEFAULT_ACTOR_ID = "system:org-knowledge-agent-fs"
DEFAULT_PURPOSE = "agent read of the mounted accepted wiki"
SYSTEM_ACTOR_REASON = "org-bound read-only accepted-wiki mount for an agent run"

#: The correction path every refused write names. The wiki is accepted truth;
#: agents never write it (D26).
WIKI_WRITE_REFUSAL_MESSAGE = (
    "the wiki is accepted truth and is read-only to agents: no rows change; "
    "propose a correction through the review queue via "
    "organization_knowledge.wiki.propose_correction"
)


class WikiWriteRefusedError(PermissionError, KnowledgeServiceError):
    """Typed refusal for any write attempt under the wiki mount."""


class AgentFsBudgetExhausted(KnowledgeServiceError):
    """Typed fail-closed error once the per-run traversal budget is spent."""


class WikiPathError(KnowledgeServiceError):
    """Typed error for path text that is not a well-formed wiki tree path."""


def encode_subject_segment(subject_key: str) -> str:
    """Encode a subject key into one safe path segment, reversibly.

    Every byte outside ``[A-Za-z0-9:-._]`` (UTF-8 encoded) becomes ``%XX``, so
    keys containing ``/``, ``\\\\``, ``..``, NUL, spaces, non-ASCII text, or a
    trailing ``.md`` stay a single segment and round-trip exactly.
    """

    text = str(subject_key)
    if not text:
        raise WikiPathError("subject_key must contain a non-whitespace value")
    out: list[str] = []
    for byte in text.encode("utf-8"):
        if byte in _SAFE_SEGMENT_BYTES:
            out.append(chr(byte))
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def decode_subject_segment(segment: str) -> str:
    """Exact inverse of :func:`encode_subject_segment`.

    Raises :class:`WikiPathError` on malformed percent escapes instead of
    guessing: an unpath-safe or corrupt segment fails closed.
    """

    text = str(segment)
    if not text:
        raise WikiPathError("wiki path segment must not be empty")
    raw = bytearray()
    index = 0
    while index < len(text):
        char = text[index]
        if char == "%":
            pair = text[index + 1 : index + 3]
            if len(pair) != 2:
                raise WikiPathError(f"malformed percent escape in wiki path segment: {text!r}")
            try:
                raw.append(int(pair, 16))
            except ValueError as exc:
                raise WikiPathError(
                    f"malformed percent escape in wiki path segment: {text!r}"
                ) from exc
            index += 3
            continue
        raw.extend(char.encode("utf-8"))
        index += 1
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WikiPathError(f"wiki path segment is not valid UTF-8: {text!r}") from exc


def kind_directory(kind: str) -> str:
    """Plural directory name for one index kind, by open English rules.

    Not a whitelist: ``concept``->``concepts``, ``entity``->``entities``,
    ``playbook``->``playbooks``, ``brief``->``briefs``, and any future kind
    the index reports derives the same way.
    """

    word = str(kind or "").strip()
    if not word:
        raise WikiPathError("wiki kind must contain a non-whitespace value")
    if word.endswith("y") and len(word) > 1 and word[-2] not in "aeiouAEIOU":
        return word[:-1] + "ies"
    if word.endswith(("s", "x", "z", "ch", "sh", "S", "X", "Z", "CH", "SH")):
        return word + "es"
    return word + "s"


def path_for_subject(
    kind: str,
    subject_key: str,
    *,
    root: str = WIKI_MOUNT,
) -> str:
    """Canonical wiki tree path for one subject (agent-visible namespace)."""

    directory = encode_subject_segment(kind_directory(kind))
    segment = encode_subject_segment(subject_key)
    base = "" if not root or root == "/" else "/" + str(root).strip("/")
    return f"{base}/{directory}/{segment}{PAGE_SUFFIX}"


def subject_key_from_path(path: str, *, root: str = WIKI_MOUNT) -> str:
    """Exact subject key encoded in a wiki page path; inverse of
    :func:`path_for_subject` for every subject key."""

    _, _, subject_key = split_wiki_path(path, root=root)
    if subject_key is None:
        raise WikiPathError(f"not a wiki page path: {path!r}")
    return subject_key


def split_wiki_path(
    path: str,
    *,
    root: str = WIKI_MOUNT,
) -> tuple[str, str | None, str | None]:
    """Split a wiki tree path into ``(request_root, kind_directory, subject_key)``.

    ``request_root`` is the mount namespace the caller used (``""`` for the
    mount-relative form, ``"/wiki"`` for the full form) so answers echo the
    caller's namespace. ``kind_directory`` is present for page and kind paths
    (advisory grouping; the subject key is the identity). ``subject_key`` is
    present only for page paths.
    """

    text = str(path or "")
    if not text.startswith("/") and not text.startswith(root):
        text = "/" + text
    mount = "/" + str(root).strip("/") if root and root != "/" else ""
    echo_root = mount if mount and (text == mount or text.startswith(mount + "/")) else ""
    remainder = text[len(echo_root) :] if echo_root else text
    if not remainder.startswith("/"):
        remainder = "/" + remainder
    pieces = [piece for piece in remainder.split("/") if piece != ""]
    if not pieces:
        return echo_root, None, None
    if len(pieces) == 1:
        return echo_root, _decode_directory(pieces[0]), None
    if len(pieces) == 2 and pieces[1].endswith(PAGE_SUFFIX):
        segment = pieces[1][: -len(PAGE_SUFFIX)]
        return echo_root, _decode_directory(pieces[0]), decode_subject_segment(segment)
    raise WikiPathError(f"not a wiki tree path: {path!r}")


def _decode_directory(directory: str) -> str:
    try:
        return decode_subject_segment(directory)
    except WikiPathError as exc:
        raise WikiPathError(f"not a wiki tree path: {directory!r}") from exc


@dataclass(frozen=True)
class TraversalBudget:
    """Per-run traversal budget: page and byte caps over one mounted run."""

    max_pages: int = 50
    max_bytes: int = 1_048_576

    def __post_init__(self) -> None:
        for name, value in (("max_pages", self.max_pages), ("max_bytes", self.max_bytes)):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise KnowledgeServiceError(f"{name} must be a positive integer")

    def as_requested(self) -> dict[str, int]:
        return {"max_pages": self.max_pages, "max_bytes": self.max_bytes}


class OrgKnowledgeBackend(BackendProtocol):
    """Org-bound, accepted-only, read-only filesystem view of the knowledge wiki.

    Construct one backend per agent run: it binds ``organization_id``, a
    :class:`TraversalBudget`, and a ``run_id`` that namespaces that run's
    receipts. Claim reads delegate to accepted-only wiki services; selected authored reads
    require a server-bound request and cannot broaden the index.
    """

    def __init__(
        self,
        organization_id: Any,
        budget: TraversalBudget | None = None,
        *,
        actor_id: str = DEFAULT_ACTOR_ID,
        permission_scope: Sequence[str] = (READ_PERMISSION,),
        purpose: str = DEFAULT_PURPOSE,
        access_grants: Sequence[str] = (),
        run_id: str | None = None,
        selected_document: SelectedDocumentRequest | None = None,
    ) -> None:
        organization = _organization_id(organization_id)
        permissions = tuple(sorted({str(value).strip() for value in permission_scope if str(value).strip()}))
        if READ_PERMISSION not in permissions:
            raise KnowledgeServiceError(f"permission scope lacks {READ_PERMISSION}")
        self._organization_id = organization
        self._budget = budget or TraversalBudget()
        self._run_id = str(run_id or uuid.uuid4().hex)
        self._selected_document = selected_document
        self._document_revision: int | None = None
        self._document_reads = 0
        self._document_refused = False
        self._document_bytes = 0
        self._pages_used = 0
        self._bytes_used = 0
        self._sequence = 0
        self._live_index_cache: list[dict[str, Any]] | None = None
        # The live page population, taken once per run (see ``_live_nodes``).
        self._live_nodes_cache: list[live_wiki.LiveWikiNode] | None = None
        # Accepted org-visible native BrainPage population, loaded once per run.
        self._native_pages_cache: list[Any] | None = None
        # Set once ``wiki_index`` reports no serving snapshot for this run; page reads
        # then go to the live rows directly instead of failing a snapshot read first.
        self._snapshot_absent = False
        self._template = KnowledgeRequestContext.from_system_principal(
            organization=organization,
            actor_id=actor_id,
            permission_scope=permissions,
            purpose=purpose,
            request_id=f"agent-fs:{self._run_id}:template",
            access_grants=tuple(access_grants),
            system_actor_reason=SYSTEM_ACTOR_REASON,
        )

    # ------------------------------------------------------------------
    # Receipts and budget
    # ------------------------------------------------------------------

    def _next_context(self, *, suffix: str) -> KnowledgeRequestContext:
        self._sequence += 1
        request_id = f"agent-fs:{self._run_id}:{self._sequence:06d}:{suffix}"
        return replace(self._template, request_id=request_id)

    def _charge_page(self, *, denied_path: str) -> None:
        """Charge one wiki page fetch before it happens; fail closed over cap."""

        if self._pages_used + 1 > self._budget.max_pages:
            self._record_budget_receipt(denied_path=denied_path)
            raise AgentFsBudgetExhausted(
                f"traversal budget exhausted ({self._budget.max_pages} page cap); "
                f"refused: {denied_path}"
            )
        self._pages_used += 1

    def _charge_bytes(self, *, payload_bytes: int, denied_path: str) -> None:
        """Charge served payload bytes; fail closed when the byte cap breaks."""

        if self._bytes_used + payload_bytes > self._budget.max_bytes:
            self._record_budget_receipt(denied_path=denied_path)
            raise AgentFsBudgetExhausted(
                f"traversal budget exhausted ({self._budget.max_bytes} byte cap); "
                f"refused: {denied_path}"
            )
        self._bytes_used += payload_bytes

    def _consumption(self) -> dict[str, int]:
        return {"pages": self._pages_used, "bytes": self._bytes_used}

    def _record_budget_receipt(self, *, denied_path: str) -> None:
        context = self._next_context(suffix="fs")
        started = time.monotonic()
        self._write_receipt(
            context,
            operation=OP_BUDGET,
            request_hash=_request_hash(OP_BUDGET, self._run_id, denied_path, context.request_id),
            result={
                "denied_path": denied_path,
                "reason": "traversal_budget_exhausted",
            },
            started=started,
            status=KnowledgeAccessReceipt.Status.TRUNCATED,
            object_count=0,
            metadata={"run_id": self._run_id, "denied_path": denied_path},
        )

    def _record_operation_receipt(
        self,
        *,
        operation: str,
        path: str,
        result: Mapping[str, Any],
        started: float,
        object_count: int,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        context = self._next_context(suffix="fs")
        receipt_metadata = {"run_id": self._run_id, "path": path}
        receipt_metadata.update(metadata or {})
        self._write_receipt(
            context,
            operation=operation,
            request_hash=_request_hash(operation, self._run_id, path, context.request_id),
            result=result,
            started=started,
            status=KnowledgeAccessReceipt.Status.SUCCEEDED,
            object_count=object_count,
            metadata=receipt_metadata,
        )

    def _write_receipt(
        self,
        context: KnowledgeRequestContext,
        *,
        operation: str,
        request_hash: str,
        result: Mapping[str, Any],
        started: float,
        status: str,
        object_count: int,
        metadata: Mapping[str, Any],
    ) -> None:
        knowledge_alias = current_tenant_db_alias()
        with transaction.atomic(using=knowledge_alias):
            _bind_database_scope(context, using=knowledge_alias)
            _record_result(
                context,
                operation=operation,
                request_hash=request_hash,
                result=result,
                started=started,
                status=status,
                object_count=object_count,
                requested_budgets=self._budget.as_requested(),
                enforced_budgets=self._budget.as_requested(),
                consumption=self._consumption(),
                metadata=metadata,
            )

    # ------------------------------------------------------------------
    # Accepted-only wiki service calls (the only reads in this layer)
    # ------------------------------------------------------------------

    def _wiki_page(self, subject_key: str) -> dict[str, Any]:
        self._charge_page(denied_path=subject_key)
        context = self._next_context(suffix="wiki")
        if self._snapshot_absent:
            return self._live_page(context, subject_key)
        try:
            return wiki_services.wiki_page(context, subject_key=subject_key)
        except KnowledgeNotFound:
            # The snapshot read model is the nightly-derived view; a subject
            # accepted after the last build (or never admitted to a snapshot)
            # is absent there. Fall back to the live accepted rows the gateway
            # already serves, under the same grant rule and page builders.
            return self._live_page(context, subject_key)

    def _live_page(
        self, context: KnowledgeRequestContext, subject_key: str
    ) -> dict[str, Any]:
        return live_wiki.live_wiki_page(
            context, subject_key=subject_key, nodes=self._live_nodes()
        )

    def _live_nodes(self) -> list[live_wiki.LiveWikiNode]:
        """The live page population, read once per run.

        Every live page read and the live index need the same grant-filtered
        population, and computing it is the whole-org admission plan. Measured
        on a 60-subject Brain without a snapshot, one grep recomputed it 21
        times (about 2.5 s per page). The tree cannot change under a single
        mount, so one read serves the run, like ``_live_index_cache``.
        """

        if self._live_nodes_cache is None:
            self._live_nodes_cache = live_wiki.live_nodes(
                self._next_context(suffix="wiki-live")
            )
        return self._live_nodes_cache

    def _wiki_index_page(self, *, offset: int, limit: int) -> dict[str, Any]:
        self._charge_page(denied_path=f"wiki_index:{offset}:{limit}")
        return wiki_services.wiki_index(
            self._next_context(suffix="wiki"),
            offset=offset,
            limit=limit,
        )

    def _live_index_rows(self, *, exclude: set[str]) -> list[dict[str, Any]]:
        """Live index rows the snapshot index does not already carry.

        Appended after the snapshot rows so a snapshot-complete tree stays
        byte-identical while a subject accepted since the last build is listed
        (and therefore readable) immediately.
        """

        if self._live_index_cache is None:
            # One live population scan per run: the tree cannot change under a
            # single mount, and the snapshot walk is already one call per page.
            self._live_index_cache = live_wiki.live_index_rows(
                self._next_context(suffix="wiki-live"), nodes=self._live_nodes()
            )
        return [
            row
            for row in self._live_index_cache
            if str(row.get("subject_key") or "") not in exclude
        ]

    def _native_brain_pages(self) -> list[Any]:
        """Accepted org-visible native ``BrainPage`` rows, loaded once per run."""

        if self._native_pages_cache is not None:
            return self._native_pages_cache
        from . import brain_reads, brain_visibility
        from .models import BrainPage
        from .services import KnowledgeScopeError

        context = self._next_context(suffix="wiki-brain")
        alias = current_tenant_db_alias()
        try:
            with transaction.atomic(using=alias):
                _bind_database_scope(context, using=alias)
                reader, organization = brain_reads._visibility_scope(context)
                if organization is None:
                    self._native_pages_cache = []
                    return self._native_pages_cache
                candidates = list(
                    BrainPage.objects.using(alias)
                    .for_organization(context.organization_id)
                    .filter(
                        status=BrainPage.Status.ACCEPTED,
                        source_projection_id__isnull=True,
                    )
                    .exclude(page_type__in=_NATIVE_BRAIN_EXCLUDED_PAGE_TYPES)
                    .order_by("slug", "id")[:AGENT_FS_INDEX_WALK_CEILING]
                )
                visible: list[Any] = []
                for page in candidates:
                    facets = page.facets if isinstance(page.facets, Mapping) else {}
                    if str(facets.get("epistemic_status") or "").strip().lower() == "debunked":
                        continue
                    if not brain_visibility.page_is_visible(page, reader, organization=organization)[0]:
                        continue
                    if not brain_reads._native_page_available(context, page):
                        continue
                    visible.append(page)
        except KnowledgeScopeError:
            # Fail closed when strict RLS storage is inactive (e.g. non-RLS unit mocks):
            # hide native BrainPages without crashing snapshot/wiki-tab reads.
            self._native_pages_cache = []
            return self._native_pages_cache
        self._native_pages_cache = visible
        return self._native_pages_cache

    def _native_index_rows(self, *, exclude: set[str]) -> list[dict[str, Any]]:
        """Native Company Brain index rows; empty when no accepted visible pages exist."""

        pages = self._native_brain_pages()
        if not pages:
            return []
        rows: list[dict[str, Any]] = []
        if NATIVE_BRAIN_INDEX_KEY not in exclude:
            rows.append(
                {
                    "kind": NATIVE_BRAIN_KIND,
                    "subject_key": NATIVE_BRAIN_INDEX_KEY,
                    "display_name": "Company Brain Index",
                }
            )
        for page in pages:
            key = f"{NATIVE_BRAIN_KEY_PREFIX}{page.id}"
            if key in exclude:
                continue
            rows.append(
                {
                    "kind": NATIVE_BRAIN_KIND,
                    "subject_key": key,
                    "display_name": str(page.title or page.slug),
                }
            )
        return rows

    def _render_native_brain_index(self, pages: Sequence[Any], *, echo_root: str) -> RenderedAgentPage:
        """Progressive-disclosure index of accepted org-visible native Company Brain pages."""

        by_type: dict[str, list[Any]] = {}
        for page in pages:
            page_type = str(getattr(page, "page_type", "") or "general").strip() or "general"
            by_type.setdefault(page_type, []).append(page)
        lines: list[str] = [
            "# Company Brain Index",
            "",
            f"Accepted organization-visible pages: {len(pages)}",
            "",
        ]
        for page_type in sorted(by_type):
            lines.append(f"## {page_type}")
            for page in sorted(by_type[page_type], key=lambda item: (str(item.title or "").lower(), str(item.slug))):
                key = f"{NATIVE_BRAIN_KEY_PREFIX}{page.id}"
                page_path = path_for_subject(NATIVE_BRAIN_KIND, key, root=echo_root or WIKI_MOUNT)
                lines.append(f"- [{page.title}]({page_path}) (`{page.slug}`)")
            lines.append("")
        return RenderedAgentPage(
            markdown="\n".join(lines).rstrip() + "\n",
            claim_lines=(),
            read_basis="live_brain_index",
        )

    def _render_native_brain_page(
        self,
        page: Any,
        *,
        visible_by_id: Mapping[str, Any],
        echo_root: str,
    ) -> RenderedAgentPage:
        """Render one accepted native ``BrainPage`` with claims and walkable links."""

        from .models import BrainClaim, BrainLink

        context = self._next_context(suffix="wiki-brain-read")
        alias = current_tenant_db_alias()
        with transaction.atomic(using=alias):
            _bind_database_scope(context, using=alias)
            claims = list(
                BrainClaim.objects.using(alias)
                .for_organization(context.organization_id)
                .filter(page_id=page.id, status=BrainClaim.Status.ACCEPTED)
                .order_by("observed_at", "id")[:50]
            )
            link_target_ids = list(
                BrainLink.objects.using(alias)
                .for_organization(context.organization_id)
                .filter(source_page_id=page.id)
                .values_list("target_page_id", flat=True)
            )
        subject_key = f"{NATIVE_BRAIN_KEY_PREFIX}{page.id}"
        as_of_str = page.as_of.isoformat() if getattr(page, "as_of", None) else ""
        verified_str = page.last_verified.isoformat() if getattr(page, "last_verified", None) else ""
        lines: list[str] = [
            "---",
            f"slug: {page.slug}",
            f"page_type: {page.page_type}",
            f"visibility: {page.visibility}",
            f"as_of: {as_of_str}",
            f"last_verified: {verified_str}",
            "---",
            "",
            f"# {page.title}",
            f"Subject key: {subject_key}",
            f"Deep link: /command-center/knowledge?page=brain%3A{page.id}",
            "",
        ]
        body = str(getattr(page, "body", "") or "").strip()
        if body:
            lines.append(body)
            lines.append("")
        if claims:
            lines.append("## Accepted Claims")
            for claim in claims:
                observed = claim.observed_at.date().isoformat() if getattr(claim, "observed_at", None) else ""
                source_ref = str(getattr(claim, "source_ref", "") or "").strip()
                meta = f" ({source_ref} · {observed})" if source_ref and observed else (
                    f" ({source_ref})" if source_ref else (f" ({observed})" if observed else "")
                )
                lines.append(f"- {str(claim.text or '').strip()}{meta}")
            lines.append("")
        related: list[Any] = []
        seen_targets: set[str] = set()
        for target_id in link_target_ids:
            tid = str(target_id)
            if tid == str(page.id) or tid in seen_targets:
                continue
            target = visible_by_id.get(tid)
            if target is not None:
                seen_targets.add(tid)
                related.append(target)
        if related:
            lines.append("## Related Pages")
            for target in sorted(related, key=lambda item: (str(item.title or "").lower(), str(item.slug))):
                tkey = f"{NATIVE_BRAIN_KEY_PREFIX}{target.id}"
                tpath = path_for_subject(NATIVE_BRAIN_KIND, tkey, root=echo_root or WIKI_MOUNT)
                lines.append(f"- [[{target.title}]] ({tpath})")
            lines.append("")
        return RenderedAgentPage(
            markdown="\n".join(lines).rstrip() + "\n",
            claim_lines=(),
            read_basis="live_brain_page",
        )

    def _render_native_subject(self, subject_key: str, *, echo_root: str) -> tuple[RenderedAgentPage, str] | None:
        """Resolve and render a native ``brain_pages`` entry (index or ``brain:<uuid>``)."""

        pages = self._native_brain_pages()
        if not pages:
            return None
        if subject_key == NATIVE_BRAIN_INDEX_KEY:
            self._charge_page(denied_path=f"{NATIVE_BRAIN_DIR}/{NATIVE_BRAIN_INDEX_KEY}")
            return self._render_native_brain_index(pages, echo_root=echo_root), "brain_page_index"
        if not subject_key.startswith(NATIVE_BRAIN_KEY_PREFIX):
            return None
        raw_id = subject_key[len(NATIVE_BRAIN_KEY_PREFIX) :]
        try:
            page_uuid = str(uuid.UUID(raw_id))
        except ValueError:
            return None
        visible_by_id = {str(p.id): p for p in pages}
        page = visible_by_id.get(page_uuid)
        if page is None:
            return None
        self._charge_page(denied_path=subject_key)
        return (
            self._render_native_brain_page(page, visible_by_id=visible_by_id, echo_root=echo_root),
            NATIVE_BRAIN_KIND,
        )

    def _walk_index(self, *, deadline: float | None = None) -> tuple[list[dict[str, Any]], bool]:
        """Bounded walk of the accepted-only index (one wiki call per page).

        Returns ``(rows, timed_out)``. With a ``deadline`` (``time.monotonic()``
        value) the walk checks the clock before each index page and before the
        live index scan, and stops with ``timed_out=True`` once it is spent: the
        rows already read are returned and the tree is known to be partial.
        """

        rows: list[dict[str, Any]] = []
        offset = 0
        while len(rows) < AGENT_FS_INDEX_WALK_CEILING:
            if _spent(deadline):
                return rows[:AGENT_FS_INDEX_WALK_CEILING], True
            try:
                page, step_timed_out = self._bounded_step(
                    deadline,
                    lambda: self._wiki_index_page(
                        offset=offset, limit=wiki_services.WIKI_INDEX_PAGE_LIMIT
                    ),
                )
            except KnowledgeNotFound:
                # No serving snapshot yet (or it has expired): the live rows
                # below are the whole tree. Never surface an empty tree for
                # knowledge the caller can read. Page reads in this run go to
                # the live rows directly from here on.
                self._snapshot_absent = True
                break
            if step_timed_out:
                return rows[:AGENT_FS_INDEX_WALK_CEILING], True
            subjects = [row for row in (page.get("subjects") or []) if isinstance(row, Mapping)]
            rows.extend(
                row
                for row in subjects
                if row.get("kind") != "wiki_article"
                and not str(row.get("subject_key", "")).startswith("article:")
            )
            pagination = page.get("pagination") or {}
            if not pagination.get("has_more") or not subjects:
                break
            offset += len(subjects)
        # Live knowledge the snapshot has not caught up to. Bounded by the same
        # ceiling and kept after the snapshot rows, so a complete snapshot is
        # unchanged and a newly accepted subject is still in the tree.
        if len(rows) < AGENT_FS_INDEX_WALK_CEILING:
            exclude = {str(row.get("subject_key") or "") for row in rows}
            if self._live_index_cache is None:
                live_rows, step_timed_out = self._bounded_step(
                    deadline, lambda: self._live_index_rows(exclude=exclude)
                )
                if step_timed_out:
                    return rows[:AGENT_FS_INDEX_WALK_CEILING], True
            else:
                live_rows = self._live_index_rows(exclude=exclude)
            rows.extend(live_rows)
        if len(rows) < AGENT_FS_INDEX_WALK_CEILING:
            exclude = {str(row.get("subject_key") or "") for row in rows}
            if self._native_pages_cache is None:
                native_rows, step_timed_out = self._bounded_step(
                    deadline, lambda: self._native_index_rows(exclude=exclude)
                )
                if step_timed_out:
                    return rows[:AGENT_FS_INDEX_WALK_CEILING], True
            else:
                native_rows = self._native_index_rows(exclude=exclude)
            rows.extend(native_rows or [])
        return rows[:AGENT_FS_INDEX_WALK_CEILING], False

    def _bounded_step(
        self, deadline: float | None, step: Callable[[], _Step]
    ) -> tuple[_Step | None, bool]:
        """Run one search step with the deadline checked before arming each statement.

        Returns ``(value, timed_out)``. The step runs in its own savepoint, and
        every statement in it gets a PostgreSQL ``statement_timeout`` equal to
        the time left before ``deadline`` (never more than the timeout the
        connection already has). A statement cancelled by that bound rolls back
        only this step and comes back as ``(None, True)``: a typed partial
        result, not an error (staging, 2026-11-11: one grep ran 90-110 s and
        ended in "canceling statement due to statement timeout", which the run
        reported as a provider failure). A step that attempts to arm another
        statement after the deadline stops and returns ``(None, True)``. A cancel
        counts as the bound only when the cancelled statement was armed by the
        deadline and PostgreSQL names a statement timeout as the reason; a cancel by request
        (``pg_cancel_backend``, an operator, a run stop) has the same SQLSTATE
        and propagates, as does any other database error. Without a deadline
        the step runs unchanged.

        Where the bound stops: the deadline is checked before each statement is
        armed, and an armed statement is cut at the time left as computed just before
        its ``set_config``; that timeout is not a hard end-to-end limit (scheduling,
        the network and cancellation can extend the response). Not bounded: the
        housekeeping around a step (the savepoint, reading the connection's
        ``statement_timeout`` before the step, the ``set_config`` that arms each
        statement, and, when the step ends, the ``set_config`` that hands the caller
        its own timeout back and the savepoint release or rollback). None of it reads
        a table and it has to run, so it can finish after the deadline.
        """

        if deadline is None:
            return step(), False
        if _spent(deadline):
            return None, True
        alias = current_tenant_db_alias()
        connection = connections[alias]
        if connection.vendor != "postgresql":
            return step(), False
        state = _BoundState()
        try:
            with transaction.atomic(using=alias):
                prior_setting, prior_ms = _current_statement_timeout(connection)
                with _statements_end_by(connection, deadline, prior_ms=prior_ms) as state:
                    value = step()
                # Hand the caller's transaction back its own timeout, verbatim: the
                # bound is transaction-local and would otherwise outlive this step.
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT set_config('statement_timeout', %s, true)", [prior_setting]
                    )
            return value, False
        except _SearchBoundSpent:
            return None, True
        except OperationalError as exc:
            if (
                _query_cancelled(exc)
                and state.armed_ms is not None
                and state.armed_by_deadline
                and _cancelled_by_statement_timeout(exc)
            ):
                return None, True
            raise

    # ------------------------------------------------------------------
    # Read-only protocol surface
    # ------------------------------------------------------------------

    def ls(self, path: str) -> LsResult:
        started = time.monotonic()
        try:
            echo_root, kind_dir, subject_key = split_wiki_path(path)
        except WikiPathError as exc:
            return LsResult(error=str(exc), entries=None)
        if subject_key is not None:
            return LsResult(error=f"not a directory: '{path}'", entries=None)
        if kind_dir == "articles":
            return LsResult(entries=[])
        rows, _ = self._walk_index()
        entries: list[FileInfo] = []
        if kind_dir is None:
            directories = sorted({kind_directory(str(row.get("kind") or "")) for row in rows})
            entries = [
                FileInfo(path=f"{echo_root}/{encode_subject_segment(name)}/", is_dir=True)
                for name in directories
            ]
        else:
            for row in rows:
                if kind_directory(str(row.get("kind") or "")) != kind_dir:
                    continue
                subject_key_text = str(row.get("subject_key") or "")
                entries.append(
                    FileInfo(
                        path=f"{echo_root}/{encode_subject_segment(kind_dir)}/{encode_subject_segment(subject_key_text)}{PAGE_SUFFIX}",
                        is_dir=False,
                    )
                )
            entries.sort(key=lambda info: str(info.get("path") or ""))
        listing_bytes = sum(len(str(info.get("path") or "")) for info in entries)
        self._charge_bytes(payload_bytes=listing_bytes, denied_path=str(path))
        self._record_operation_receipt(
            operation=OP_LIST,
            path=str(path),
            result={"entries": [info.get("path") for info in entries]},
            started=started,
            object_count=len(entries),
        )
        return LsResult(entries=entries)

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        started = time.monotonic()
        try:
            echo_root, kind_dir, subject_key = split_wiki_path(file_path)
        except WikiPathError as exc:
            return ReadResult(error=str(exc))
        if subject_key is None:
            return ReadResult(error=f"File '{file_path}' is a directory")
        if kind_dir == "articles" or subject_key.startswith("article:"):
            # The read_file formatter echoes its validated path in size notices.
            # Keep this operation's spelling equal to the budgeted virtual file;
            # CompositeBackend legitimately strips only the /wiki mount prefix.
            if file_path != path_for_subject("article", subject_key, root=echo_root):
                return ReadResult(error="Selected document requires its canonical file path.")
            return self._read_selected_document(subject_key, offset=offset, limit=limit)
        if kind_dir == NATIVE_BRAIN_DIR or subject_key.startswith(NATIVE_BRAIN_KEY_PREFIX):
            if kind_dir != NATIVE_BRAIN_DIR:
                return ReadResult(error=f"File '{file_path}' not found")
            native_rendered = self._render_native_subject(subject_key, echo_root=echo_root)
            if native_rendered is None:
                return ReadResult(error=f"File '{file_path}' not found")
            rendered, native_kind = native_rendered
            payload_bytes = len(rendered.markdown.encode("utf-8"))
            self._charge_bytes(payload_bytes=payload_bytes, denied_path=str(file_path))
            result = slice_read_response(create_file_data(rendered.markdown), offset, limit)
            if result.error is not None or result.file_data is None:
                return result
            content = str(result.file_data.get("content") or "")
            self._record_operation_receipt(
                operation=OP_READ,
                path=str(file_path),
                result={
                    "subject_key": subject_key,
                    "kind": native_kind,
                    "rendered_bytes": payload_bytes,
                    "provenance_schema": WINDOW_PROVENANCE_SCHEMA,
                    "delivery_boundary": DELIVERY_BOUNDARY_BACKEND_RESULT,
                    "read_basis": rendered.read_basis,
                    "window": {
                        "offset": offset,
                        "limit": limit,
                        "start_line": result.start_line,
                        "end_line": result.end_line,
                        "total_lines": result.total_lines,
                        "next_offset": result.next_offset,
                        "returned_bytes": len(content.encode("utf-8")),
                        "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                    },
                    "rendered_claim_revisions": [],
                },
                started=started,
                object_count=1,
                metadata={"echo_root": echo_root, "kind_directory": kind_dir},
            )
            return result
        try:
            page = self._wiki_page(subject_key)
        except KnowledgeNotFound:
            return ReadResult(error=f"File '{file_path}' not found")
        rendered = _render_agent_page(page)
        payload_bytes = len(rendered.markdown.encode("utf-8"))
        # The charge is the full render, before slicing (budget semantics are
        # unchanged); the receipt describes only the window actually returned.
        self._charge_bytes(payload_bytes=payload_bytes, denied_path=str(file_path))
        result = slice_read_response(create_file_data(rendered.markdown), offset, limit)
        if result.error is not None or result.file_data is None:
            # Nothing was delivered (e.g. offset past the end): no success receipt.
            return result
        content = str(result.file_data.get("content") or "")
        self._record_operation_receipt(
            operation=OP_READ,
            path=str(file_path),
            result={
                "subject_key": subject_key,
                "kind": page.get("kind"),
                "rendered_bytes": payload_bytes,
                "provenance_schema": WINDOW_PROVENANCE_SCHEMA,
                "delivery_boundary": DELIVERY_BOUNDARY_BACKEND_RESULT,
                "read_basis": rendered.read_basis,
                "window": {
                    "offset": offset,
                    "limit": limit,
                    "start_line": result.start_line,
                    "end_line": result.end_line,
                    "total_lines": result.total_lines,
                    "next_offset": result.next_offset,
                    "returned_bytes": len(content.encode("utf-8")),
                    "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                },
                "rendered_claim_revisions": [
                    {"revision_id": str(span.revision_id), "line": span.line}
                    for span in _window_claim_spans(rendered.claim_lines, result, content)
                ],
            },
            started=started,
            object_count=1,
            metadata={"echo_root": echo_root, "kind_directory": kind_dir},
        )
        return result

    def _read_selected_document(self, subject_key: str, *, offset: int, limit: int) -> ReadResult:
        request = self._selected_document
        if self._document_refused:
            return ReadResult(
                error="Selected document unavailable: this operation was refused. Start a new user request."
            )
        if request is None or subject_key != request.subject_key:
            return ReadResult(error="Selected document unavailable: operation binding required.")
        if self._document_reads >= request.profile.budgets.max_live_reads:
            return ReadResult(error="Selected document unavailable: read budget exhausted.")
        self._charge_page(denied_path=subject_key)
        self._document_reads += 1
        result = read_selected_document(
            self._next_context(suffix="document"),
            request,
            offset=offset,
            limit=limit,
            expected_revision=self._document_revision,
            max_bytes=min(
                self._budget.max_bytes - self._bytes_used,
                request.profile.budgets.max_context_tokens * 4 - self._document_bytes,
            ),
        )
        if not isinstance(result, DocumentRead):
            self._document_refused = True
            return ReadResult(
                error=f"Selected document {result.status}: {result.reason}. No body was returned for this answer."
            )
        self._document_revision = result.revision_number
        self._charge_bytes(payload_bytes=result.output_budget_bytes, denied_path=subject_key)
        self._document_bytes += result.output_budget_bytes
        return ReadResult(
            file_data=create_file_data(result.content),
            start_line=result.start_line,
            end_line=result.end_line,
            total_lines=result.total_lines,
            next_offset=result.next_offset,
        )

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        responses: list[FileDownloadResponse] = []
        for path in paths:
            result = self.read(path)
            if result.error is not None or result.file_data is None:
                responses.append(
                    FileDownloadResponse(path=str(path), content=None, error="file_not_found")
                )
                continue
            content = str(result.file_data.get("content") or "").encode("utf-8")
            responses.append(FileDownloadResponse(path=str(path), content=content, error=None))
        return responses

    def grep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,  # noqa: A002 - protocol parameter name
        *,
        max_count: int | None = None,
    ) -> GrepResult:
        started = time.monotonic()
        needle = str(pattern or "")
        if not needle:
            return GrepResult(error="pattern must contain a non-whitespace value")
        try:
            echo_root, kind_dir, _ = split_wiki_path(path if path is not None else "/")
        except WikiPathError as exc:
            return GrepResult(error=str(exc))
        if kind_dir == "articles":
            return GrepResult(matches=[])
        found: list[GrepMatch] = []
        spans_by_path: dict[str, dict[int, ClaimLineSpan]] = {}
        truncated = False
        rendered = 0
        cap_exceeded = False
        deadline = started + AGENT_FS_SEARCH_SECONDS
        rows, timed_out = self._walk_index(deadline=deadline)
        truncated = timed_out
        for row in rows:
            if cap_exceeded:
                break
            if rendered >= AGENT_FS_GREP_RENDER_CEILING:
                truncated = True
                break
            row_kind_dir = kind_directory(str(row.get("kind") or ""))
            if kind_dir is not None and row_kind_dir != kind_dir:
                continue
            subject_key = str(row.get("subject_key") or "")
            page_path = (
                f"{echo_root}/{encode_subject_segment(row_kind_dir)}/"
                f"{encode_subject_segment(subject_key)}{PAGE_SUFFIX}"
            )
            if glob is not None and not _glob_match(glob, page_path, echo_root):
                continue
            if _spent(deadline):
                # The search bound is spent: return what matched so far, marked
                # partial, instead of rendering more pages in silence.
                timed_out = True
                truncated = True
                break
            if row.get("kind") == NATIVE_BRAIN_KIND:
                native_rendered, step_timed_out = self._bounded_step(
                    deadline,
                    lambda sk=subject_key: self._render_native_subject(sk, echo_root=echo_root),
                )
                if step_timed_out:
                    timed_out = True
                    truncated = True
                    break
                if native_rendered is None:
                    continue
                rendered_page = native_rendered[0]
            else:
                try:
                    page, step_timed_out = self._bounded_step(
                        deadline, lambda: self._wiki_page(subject_key)
                    )
                except KnowledgeNotFound:
                    continue
                if step_timed_out:
                    timed_out = True
                    truncated = True
                    break
                rendered_page = _render_agent_page(page)
            rendered += 1
            markdown = rendered_page.markdown
            spans_by_path[page_path] = {span.line: span for span in rendered_page.claim_lines}
            payload_bytes = len(markdown.encode("utf-8"))
            self._charge_bytes(payload_bytes=payload_bytes, denied_path=page_path)
            for line_number, line in enumerate(markdown.splitlines(), start=1):
                if needle in line:
                    found.append(GrepMatch(path=page_path, line=line_number, text=line))
                    if max_count is not None and len(found) > max_count:
                        # max_count+1 matches PROVE truncation: stop scanning and
                        # rendering here (protocol max_count stop contract) so the
                        # remaining traversal budget is not spent on matches that
                        # could never be returned.
                        cap_exceeded = True
                        truncated = True
                        break
        if max_count is not None and len(found) > max_count:
            matches: list[GrepMatch] = found[:max_count]
        else:
            matches = found
        # Provenance comes from the RETURNED matches only, never the overflow
        # match that proved truncation, and never from parsing match text.
        returned = [[match["path"], match["line"], match["text"]] for match in matches]
        claim_revisions: list[dict[str, Any]] = []
        for match in matches:
            span = spans_by_path.get(match["path"], {}).get(match["line"])
            if span is not None and match["text"].startswith(_claim_line_prefix(span.revision_id)):
                claim_revisions.append(
                    {"path": match["path"], "line": match["line"], "revision_id": str(span.revision_id)}
                )
        self._record_operation_receipt(
            operation=OP_SEARCH,
            path=str(path or "/"),
            result={
                "pattern": needle,
                "match_count": len(matches),
                "truncated": truncated,
                "provenance_schema": WINDOW_PROVENANCE_SCHEMA,
                "delivery_boundary": DELIVERY_BOUNDARY_BACKEND_RESULT,
                "returned_matches_sha256": hashlib.sha256(
                    json.dumps(returned, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                ).hexdigest(),
                "rendered_claim_revisions": claim_revisions,
            },
            started=started,
            object_count=len(matches),
            metadata={
                "mode": "grep",
                "glob": glob,
                "rendered_pages": rendered,
                "timed_out": timed_out,
            },
        )
        return GrepResult(matches=matches, truncated=truncated)

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        started = time.monotonic()
        try:
            echo_root, kind_dir, _ = split_wiki_path(path if path is not None else "/")
        except WikiPathError as exc:
            return GlobResult(error=str(exc))
        if kind_dir == "articles":
            return GlobResult(matches=[])
        rows, timed_out = self._walk_index(deadline=started + AGENT_FS_SEARCH_SECONDS)
        matches: list[FileInfo] = []
        truncated = timed_out or len(rows) >= AGENT_FS_INDEX_WALK_CEILING
        for row in rows:
            row_kind_dir = kind_directory(str(row.get("kind") or ""))
            if kind_dir is not None and row_kind_dir != kind_dir:
                continue
            subject_key = str(row.get("subject_key") or "")
            page_path = (
                f"{echo_root}/{encode_subject_segment(row_kind_dir)}/"
                f"{encode_subject_segment(subject_key)}{PAGE_SUFFIX}"
            )
            if _glob_match(pattern, page_path, echo_root):
                matches.append(FileInfo(path=page_path, is_dir=False))
        matches.sort(key=lambda info: str(info.get("path") or ""))
        self._record_operation_receipt(
            operation=OP_SEARCH,
            path=str(path or "/"),
            result={"pattern": str(pattern), "match_count": len(matches), "truncated": truncated},
            started=started,
            object_count=len(matches),
            metadata={"mode": "glob", "timed_out": timed_out},
        )
        return GlobResult(matches=matches, truncated=truncated)

    # ------------------------------------------------------------------
    # Write refusal: the accepted wiki is read-only to every agent
    # ------------------------------------------------------------------

    def write(self, file_path: str, content: str) -> WriteResult:
        raise WikiWriteRefusedError(WIKI_WRITE_REFUSAL_MESSAGE)

    def edit(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,  # noqa: FBT001, FBT002 - protocol signature
    ) -> EditResult:
        raise WikiWriteRefusedError(WIKI_WRITE_REFUSAL_MESSAGE)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        raise WikiWriteRefusedError(WIKI_WRITE_REFUSAL_MESSAGE)

    def delete(self, file_path: str) -> DeleteResult:
        raise WikiWriteRefusedError(WIKI_WRITE_REFUSAL_MESSAGE)

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        raise WikiWriteRefusedError(WIKI_WRITE_REFUSAL_MESSAGE)

    async def aedit(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,  # noqa: FBT001, FBT002 - protocol signature
    ) -> EditResult:
        raise WikiWriteRefusedError(WIKI_WRITE_REFUSAL_MESSAGE)

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        raise WikiWriteRefusedError(WIKI_WRITE_REFUSAL_MESSAGE)

    async def adelete(self, file_path: str) -> DeleteResult:
        raise WikiWriteRefusedError(WIKI_WRITE_REFUSAL_MESSAGE)


def _organization_id(organization_id: Any) -> uuid.UUID:
    raw = getattr(organization_id, "id", organization_id)
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError) as exc:
        raise KnowledgeServiceError("organization scope must be a UUID") from exc


def _spent(deadline: float | None) -> bool:
    """True once a ``time.monotonic()`` deadline has passed; ``None`` never expires."""

    return deadline is not None and time.monotonic() >= deadline


def _current_statement_timeout(connection) -> tuple[str, int]:
    """The connection's ``statement_timeout``: its setting text and its value in ms.

    The text is what a restore writes back unchanged. The milliseconds round a
    sub-millisecond setting up to 1, so a configured timeout never reads as 0
    ("no timeout").
    """

    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('statement_timeout')")
        setting = str(cursor.fetchone()[0]).strip()
    return setting, statement_timeout_setting_ms(setting)


def statement_timeout_setting_ms(setting: str) -> int:
    """A PostgreSQL ``statement_timeout`` setting text in milliseconds (0 means none)."""

    match = re.fullmatch(r"(\d+)\s*(us|ms|s|min|h|d)?", str(setting).strip())
    if match is None:
        raise KnowledgeServiceError(f"unrecognized statement_timeout setting: {setting!r}")
    scale = {None: 1, "us": 0.001, "ms": 1, "s": 1000, "min": 60_000, "h": 3_600_000, "d": 86_400_000}
    value = int(match[1]) * scale[match[2]]
    return 0 if value == 0 else max(1, math.ceil(value))


def bounded_statement_timeout_ms(remaining_seconds: float, prior_ms: int) -> int:
    """The ``statement_timeout`` one search statement gets, in milliseconds.

    Round remaining time up to milliseconds with a 1 ms minimum (0 would mean no
    timeout); preserve any shorter configured timeout.
    """

    remaining_ms = max(1, math.ceil(remaining_seconds * 1000))
    return remaining_ms if prior_ms <= 0 else min(remaining_ms, prior_ms)


class _SearchBoundSpent(Exception):
    """The deadline was reached before arming the next statement."""


@dataclass
class _BoundState:
    """The last bounded statement that raised: the timeout it was armed with, and whether that
    timeout came from the search deadline rather than the connection's own setting."""

    armed_ms: int | None = None
    armed_by_deadline: bool = False


@contextmanager
def _statements_end_by(connection, deadline: float, *, prior_ms: int) -> Iterator[_BoundState]:
    """Arm each non-savepoint statement using the remaining deadline and prior timeout."""

    state = _BoundState()

    def bound(execute, sql, params, many, context):
        if _SAVEPOINT_SQL.fullmatch(str(sql)):
            return execute(sql, params, many, context)
        # A statement armed with the 1 ms floor can still finish, so once the deadline has
        # passed a step of many fast statements would run on past it: stop before the next one.
        # The check is before the arming set_config; the timeout below is the time left at
        # that moment, so a statement can end after the deadline.
        if _spent(deadline):
            raise _SearchBoundSpent()
        state.armed_ms = None
        state.armed_by_deadline = False
        timeout_ms = bounded_statement_timeout_ms(deadline - time.monotonic(), prior_ms)
        execute(
            "SELECT set_config('statement_timeout', %s, true)",
            [f"{timeout_ms}ms"],
            False,
            context,
        )
        try:
            return execute(sql, params, many, context)
        except Exception:
            state.armed_ms = timeout_ms
            state.armed_by_deadline = prior_ms <= 0 or timeout_ms < prior_ms
            raise

    with connection.execute_wrapper(bound):
        yield state


def _query_cancelled(exc: OperationalError) -> bool:
    """True for PostgreSQL ``query_canceled`` (57014), the code a statement timeout raises."""

    cause = exc.__cause__
    return (getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)) == "57014"


def _cancelled_by_statement_timeout(exc: OperationalError) -> bool:
    """True when PostgreSQL names ``statement_timeout`` as the reason for the cancel.

    57014 is shared: "canceling statement due to statement timeout" is the bound,
    "canceling statement due to user request" is ``pg_cancel_backend``. Timing cannot tell
    them apart (a statement armed with 1 ms is cancelled either way), the server's reason can.
    A server with non-English ``lc_messages`` fails this check, so its cancel propagates as an
    error rather than being reported as a partial result.
    """

    cause = exc.__cause__
    diag = getattr(cause, "diag", None)
    reason = getattr(diag, "message_primary", None) or str(cause or "")
    return "statement timeout" in reason


def _glob_match(pattern: str, page_path: str, echo_root: str) -> bool:
    """Match a glob against the full page path or its name under the base."""

    candidates = [page_path, page_path.rsplit("/", 1)[-1]]
    relative = page_path[len(echo_root) :] if echo_root and page_path.startswith(echo_root) else page_path
    candidates.append(relative)
    return any(fnmatch.fnmatchcase(candidate, pattern) for candidate in candidates)


# ----------------------------------------------------------------------
# Deterministic markdown rendering (presentation only)
# ----------------------------------------------------------------------


def render_wiki_page(
    page: Mapping[str, Any],
    *,
    audience: str = "agent",
    slug_by_display_name: Mapping[str, str] | None = None,
    display_names_by_slug: Mapping[str, str] | None = None,
    known_slugs: frozenset[str] | None = None,
) -> str:
    """Render one existing ``wiki_page`` JSON payload to deterministic markdown.

    Presentation only: same section set the Wiki tab shows — identity, claims
    with citations (source · locator · as-of), links/backlinks, freshness and
    stale banners, contradictions, unknowns — with no LLM and no rewording of
    stored claims.

    ``audience`` selects between the two renderings of the same data:

    - ``"agent"`` (default) is the pinned agent-mount output and must stay
      byte-for-byte identical to the golden ``tests/test_agent_fs.py`` pins.
      Each claim bullet starts with the renderer-owned reader address of its
      own accepted revision (``docs/architecture/adr-agent-wiki-revision-citations.md``);
      :func:`_render_agent_page` returns the same bytes plus typed claim spans.
    - ``"human"`` renders the same ``wiki_page`` data for the read-only Brain
      export file a person opens in Obsidian: the vocabulary of
      ``docs/brain-wiki-vocabulary.md`` (Sources, Needs a fresh look, plain
      dates), no raw subject keys, UUIDs or ISO timestamps, YAML frontmatter,
      and internal links rewritten to ``[[subject_slug|Display name]]``.

    The link maps are export-supplied so a link is only emitted when its
    target page is actually in the export: ``slug_by_display_name`` resolves
    relationship rows (which carry only a display name),
    ``display_names_by_slug`` names concept-claim subjects (which carry only
    a slug), and ``known_slugs`` is the set of exported page slugs. With no
    maps, unresolvable names render as plain text and the file stays valid.
    """

    if audience == "human":
        return _render_wiki_page_human(
            page,
            slug_by_display_name=dict(slug_by_display_name or {}),
            display_names_by_slug=dict(display_names_by_slug or {}),
            known_slugs=frozenset(known_slugs or ()),
        )
    if audience != "agent":
        raise KnowledgeServiceError(f"unknown renderer audience: {audience!r}")
    return _render_agent_page(page).markdown


@dataclass(frozen=True)
class ClaimLineSpan:
    """One renderer-owned claim bullet: its physical line and claim revision.

    ``line`` is 1-indexed under ``str.splitlines()`` — the same line semantics
    ``slice_read_response`` offsets and ``grep`` line numbers use — and is the
    line whose start carries the claim's reader address. Continuation lines of
    a multi-line claim are never ownership spans.
    """

    line: int
    revision_id: uuid.UUID


@dataclass(frozen=True)
class RenderedAgentPage:
    """Closed result of one agent render: the markdown plus typed claim spans.

    Provenance consumers (``read``/``grep`` receipts) use ``claim_lines``; they
    never parse the markdown, so stored claim text cannot forge provenance.
    """

    markdown: str
    claim_lines: tuple[ClaimLineSpan, ...]
    read_basis: str


def _claim_revision_uuid(value: Any) -> uuid.UUID | None:
    """The claim row's own revision id, or ``None`` when it is not a UUID."""

    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _claim_line_prefix(revision_id: uuid.UUID) -> str:
    """Renderer-controlled start of a claim bullet line, up to the stored text."""

    address = CLAIM_READER_ADDRESS_TEMPLATE.format(revision_id=str(revision_id))
    return f"- [claim {address}] "


def _window_claim_spans(
    spans: Sequence[ClaimLineSpan],
    result: ReadResult,
    content: str,
) -> list[ClaimLineSpan]:
    """Spans whose bullet line lies inside the returned window, in order.

    Each kept span is re-checked against the returned bytes (the window is
    LF-normalized but keeps ``str.splitlines`` line counts), so any
    misalignment fails closed to "not recorded".
    """

    start_line, end_line = result.start_line, result.end_line
    if start_line is None or end_line is None or start_line < 1:
        return []
    returned_lines = content.splitlines()
    kept: list[ClaimLineSpan] = []
    for span in spans:
        if not start_line <= span.line <= end_line:
            continue
        index = span.line - start_line
        if index < len(returned_lines) and returned_lines[index].startswith(
            _claim_line_prefix(span.revision_id)
        ):
            kept.append(span)
    return kept


def _render_agent_page(page: Mapping[str, Any]) -> RenderedAgentPage:
    """Agent-audience render of one ``wiki_page`` payload with claim spans."""

    identity = dict(page.get("identity") or {})
    display_name = str(identity.get("display_name") or page.get("subject_key") or "Untitled")
    snapshot_as_of = page.get("snapshot_as_of") or "unknown"
    basis = str(page.get("read_basis") or "snapshot")
    bullets: list[tuple[int, uuid.UUID]] = []
    lines: list[str] = [
        f"# {display_name}",
        "",
        (
            f"Accepted knowledge only · {basis} as of "
            f"{snapshot_as_of}. Human corrections route to the review queue."
        ),
        "",
        "## Identity",
        f"- Subject key: {page.get('subject_key', '')}",
        f"- Kind: {page.get('kind', '')}",
    ]
    for label, key in (
        ("Object type", "object_type"),
        ("Claim type", "claim_type"),
        ("Subject ref", "subject_ref"),
    ):
        if identity.get(key):
            lines.append(f"- {label}: {identity[key]}")

    claims = [claim for claim in (page.get("claims") or []) if isinstance(claim, Mapping)]
    lines.extend(["", "## What the company believes"])
    if not claims:
        lines.append("_No accepted claims._")
    for claim in claims:
        revision_id = _claim_revision_uuid(claim.get("revision_id"))
        tail = f"**{claim.get('claim_type', '')}** — {claim.get('claim_text', '')}"
        if revision_id is None:
            lines.append(f"- {tail}")
        else:
            bullets.append((len(lines), revision_id))
            lines.append(f"{_claim_line_prefix(revision_id)}{tail}")
        citation = dict(claim.get("citation") or {})
        lines.append(
            "  - Citation: "
            f"{citation.get('source_type', '')} · {citation.get('locator', '')} · "
            f"as-of {citation.get('as_of', claim.get('as_of', ''))}"
        )
        lines.append(f"  - Epistemic class: {claim.get('epistemic_class', '')}")
        lines.append(f"  - As of: {claim.get('as_of', '')}")
        if claim.get("subject"):
            lines.append(f"  - Subject: {claim['subject']}")
    if page.get("claims_truncated"):
        lines.append("> Claim list truncated at the page ceiling.")

    members = [member for member in (page.get("members") or []) if isinstance(member, Mapping)]
    if page.get("members") is not None:
        lines.extend(["", "## Members"])
        if not members:
            lines.append("_No members._")
        for member in members:
            lines.append(
                f"- {member.get('display_name', '')} "
                f"({member.get('subject_key', '')}, {member.get('claim_count', 0)} claims)"
            )

    relationships = dict(page.get("relationships") or {})
    lines.extend(["", "## Backlinks and links"])
    for title, key, arrow in (
        ("Outgoing", "out", "→"),
        ("Incoming", "in", "←"),
    ):
        rows = [row for row in (relationships.get(key) or []) if isinstance(row, Mapping)]
        lines.append(f"### {title}")
        if not rows:
            lines.append("_None._")
        for row in rows:
            evidence = row.get("evidence_revision_id") or "none"
            # A walkable link names the neighbour's own page path, so the agent
            # reads it with read_file instead of guessing a path from a name.
            # The wiki read only returns rows for granted, accepted neighbours.
            other_key = str(row.get("other_subject_key") or "").strip()
            where = f"{path_for_subject('entity', other_key)}; " if other_key else ""
            lines.append(
                f"- {row.get('relationship_type', '')} {arrow} "
                f"{row.get('other_display_name', '')} ({where}evidence revision {evidence})"
            )

    freshness = dict(page.get("freshness") or {})
    lines.extend(
        [
            "",
            "## Freshness",
            f"- Newest claim as of: {freshness.get('newest_claim_as_of') or 'none'}",
            f"- Oldest claim as of: {freshness.get('oldest_claim_as_of') or 'none'}",
        ]
    )
    stale = [str(value) for value in (freshness.get("stale_claim_types") or [])]
    if stale:
        lines.append(f"> Some claims are stale. Older than 30 days: {', '.join(stale)}.")

    invalidations = [
        row for row in (page.get("contradictions_and_invalidations") or []) if isinstance(row, Mapping)
    ]
    lines.extend(["", "## Contradictions on record"])
    if not invalidations:
        lines.append("_None on record._")
    for row in invalidations:
        lines.append(
            f"- {row.get('reason', '')} — revision {row.get('revision_id', '')} "
            f"(invalidated {row.get('invalidated_at', '')})"
        )

    unknowns = dict(page.get("unknowns") or {})
    unknown_types = [str(value) for value in (unknowns.get("claim_types") or [])]
    lines.extend(["", "## Known unknowns"])
    if not unknown_types:
        lines.append("_None._")
    else:
        for claim_type in unknown_types:
            lines.append(f"- {claim_type}")

    markdown = "\n".join(lines) + "\n"
    # Physical line of each logical entry under str.splitlines(): every entry
    # is followed by exactly one "\n", which never merges with the next
    # entry's first character, so per-entry line-break counts are additive
    # (an entry ending in "\r" merges with its own "\n" inside the count).
    entry_lines: list[int] = []
    physical = 1
    for entry in lines:
        entry_lines.append(physical)
        physical += len((entry + "\n").splitlines())
    physical_lines = markdown.splitlines()
    spans: list[ClaimLineSpan] = []
    for entry_index, revision_id in bullets:
        line = entry_lines[entry_index]
        # Self-check of the renderer's own output position; drop on mismatch.
        if line <= len(physical_lines) and physical_lines[line - 1].startswith(
            _claim_line_prefix(revision_id)
        ):
            spans.append(ClaimLineSpan(line=line, revision_id=revision_id))
    return RenderedAgentPage(markdown=markdown, claim_lines=tuple(spans), read_basis=basis)


# ----------------------------------------------------------------------
# Human export rendering (Slice 8b-1) — same data, Brain vocabulary
# ----------------------------------------------------------------------
#
# The human arm is a separate section-rendering function on purpose: sharing
# the agent section code line for line could not produce the vocabulary-clean
# output without touching the pinned agent golden bytes (every line changes:
# no subject keys, no UUIDs, no ISO timestamps, plain dates, link syntax).
# Both arms read the same ``wiki_page`` payload and keep the same section set.

_HUMAN_KIND_LABELS = {"motion_brief": "Motion brief", "cluster": "Group of pages"}


def _human_kind_label(kind: str) -> str:
    return _HUMAN_KIND_LABELS.get(kind, str(kind or "").strip().capitalize() or "Page")


def _human_plain_date(value: Any) -> str:
    """One stored as-of value as a plain date (``September 1, 2026``).

    Raw ISO text never reaches a human file, so an unparseable value fails
    loud rather than leaking the stored wire format.
    """

    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise KnowledgeServiceError(
            f"human export cannot render an unrecognized as-of value: {text!r}"
        ) from exc
    return f"{parsed:%B} {parsed.day}, {parsed.year}"


def _human_source_content(citation: Mapping[str, Any], *, fallback_as_of: Any = None) -> str:
    """Canonical content of one rendered ``Source:`` line, after the label.

    The body renders one ``Source:`` line per citation exactly from this
    string, and :func:`_human_sources` hashes it into the page's scan-safe
    provenance refs, so a consumer can resolve every ``sources`` entry
    against the page bytes with no hidden input.
    """

    cited_date = _human_plain_date(citation.get("as_of") or fallback_as_of) or "an unknown date"
    return (
        f"{citation.get('source_type', '')} · {citation.get('locator', '')} · "
        f"as of {cited_date}"
    )


def _human_sources(page: Mapping[str, Any], kind: str) -> list[dict[str, str]]:
    """Scan-safe provenance refs for one page's frontmatter (OKF §5.1).

    One entry per distinct rendered ``Source:`` line, in first-appearance
    order, ids ``s1..sn``. The entry's ``resource`` (OKF-required within an
    entry) is a non-followable content-hash descriptor — ``sha256:<hex>``
    over the line's canonical bytes — so provenance is matchable across
    pages and verifiable against the page body while no raw UUID, subject
    key or ISO timestamp crosses the export vocabulary wall. A page that
    renders no sources (an authored article, a motion brief whose provenance
    is its linked playbook) carries an empty list.
    """

    contents: list[str] = []
    for claim in page.get("claims") or []:
        if isinstance(claim, Mapping):
            contents.append(
                _human_source_content(
                    dict(claim.get("citation") or {}), fallback_as_of=claim.get("as_of")
                )
            )
    if kind == "playbook":
        for binding in page.get("bindings") or []:
            if isinstance(binding, Mapping):
                contents.append(_human_source_content(dict(binding.get("citation") or {})))
    entries: list[dict[str, str]] = []
    seen: set[str] = set()
    for content in contents:
        if content in seen:
            continue
        seen.add(content)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        entries.append({"id": f"s{len(entries) + 1}", "resource": f"sha256:{digest}"})
    return entries


def _human_yaml_frontmatter(*, sources: Sequence[Any] = (), **fields: Any) -> list[str]:
    """Frontmatter lines whose values are always valid YAML (OKF v0.2).

    The envelope is additive: a required ``type`` (OKF §11.2) mirrors the
    page ``kind``, the human keys (``title``/``kind``/``subject_slug``/
    ``as_of``/``source_count``) keep their own vocabulary, and ``sources``
    (OKF §5.1) carries the page's scan-safe provenance refs from
    :func:`_human_sources` (empty list when the page cites nothing). OKF's
    optional timestamp-valued families (``generated.at``, ``verified``,
    ``stale_after``) are deliberately absent: their conformant values are
    ISO datetimes, which the export vocabulary wall bans — freshness is
    carried by the plain-date ``as_of`` key instead.

    ``json.dumps`` output is a valid YAML value (YAML is a JSON superset),
    so titles containing quotes or colons still parse cleanly and no YAML
    library dependency is added for the export path.
    """

    lines = ["---"]
    lines.append(f"type: {json.dumps(str(fields.get('kind') or 'page'))}")
    for key, value in fields.items():
        lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    lines.append(f"sources: {json.dumps(list(sources), ensure_ascii=False)}")
    lines.append("---")
    return lines


def _human_source_count(page: Mapping[str, Any], kind: str) -> int:
    """Sources backing one page, from the page data only.

    Each claim on an entity or concept page carries one citation, so the
    claim count is the source count. Playbook sources are its bound citations.
    A motion brief lists the values resolved from sources, so each resolved
    value counts as one source.
    """

    if kind == "playbook":
        bindings = [row for row in (page.get("bindings") or []) if isinstance(row, Mapping)]
        return len(bindings)
    if kind == "motion_brief":
        resolved = page.get("bindings_resolved")
        if not isinstance(resolved, Mapping):
            return 0
        return len([value for value in resolved.values() if str(value or "").strip()])
    claims = [row for row in (page.get("claims") or []) if isinstance(row, Mapping)]
    return len(claims)


def _human_link(
    name: Any,
    slug: Any,
    *,
    slug_by_display_name: Mapping[str, str],
    display_names_by_slug: Mapping[str, str],
    known_slugs: frozenset[str],
) -> str:
    """One internal link as ``[[subject_slug|Display name]]`.

    A slug outside ``known_slugs`` (its page is not in the export) renders as
    plain display text, so every emitted link resolves to an exported file.
    """

    text = str(name or "").strip()
    if not text and slug:
        text = display_names_by_slug.get(str(slug), "")
    if not text:
        text = "Untitled"
    slug_text = str(slug or "").strip()
    if not slug_text:
        slug_text = slug_by_display_name.get(text, "")
    if slug_text and slug_text in known_slugs:
        return f"[[{slug_text}|{text}]]"
    return text


def _render_wiki_page_human(
    page: Mapping[str, Any],
    *,
    slug_by_display_name: Mapping[str, str],
    display_names_by_slug: Mapping[str, str],
    known_slugs: frozenset[str],
) -> str:
    """Render ``wiki_page`` data as a human-facing Brain export file."""

    def link(name: Any, slug: Any) -> str:
        return _human_link(
            name,
            slug,
            slug_by_display_name=slug_by_display_name,
            display_names_by_slug=display_names_by_slug,
            known_slugs=known_slugs,
        )

    identity = dict(page.get("identity") or {})
    kind = str(page.get("kind") or "")
    display_name = str(identity.get("display_name") or "").strip() or "Untitled"
    snapshot_date = _human_plain_date(page.get("snapshot_as_of")) or "an unknown date"
    lines: list[str] = []
    lines.extend(
        _human_yaml_frontmatter(
            title=display_name,
            kind=kind,
            subject_slug=str(page.get("subject_slug") or ""),
            as_of=str(page.get("snapshot_as_of") or ""),
            source_count=_human_source_count(page, kind),
            sources=_human_sources(page, kind),
        )
    )
    lines.extend(
        [
            "",
            f"# {display_name}",
            "",
            (
                f"Published knowledge only · current as of {snapshot_date}. To suggest a "
                "fix, open this page in the Brain and choose Suggest a fix; every fix "
                "goes to review first."
            ),
            "",
            "## About this page",
            f"- Kind: {_human_kind_label(kind)}",
        ]
    )
    if kind == "motion_brief":
        pinned = dict(page.get("playbook") or {})
        lines.append(f"- Playbook: {link(pinned.get('title'), pinned.get('subject_slug'))}")
        if identity.get("revision"):
            lines.append(f"- Revision: {identity['revision']}")
    for label, key in (("Claim type", "claim_type"), ("Object type", "object_type")):
        if identity.get(key):
            lines.append(f"- {label}: {identity[key]}")
    if kind == "playbook":
        if identity.get("motion_type"):
            lines.append(f"- Motion type: {identity['motion_type']}")
        if identity.get("status"):
            lines.append(f"- Status: {identity['status']}")
        if identity.get("revision"):
            lines.append(f"- Revision: {identity['revision']}")
    if identity.get("subject_ref"):
        lines.append(f"- Record: {identity['subject_ref']}")

    claims = [claim for claim in (page.get("claims") or []) if isinstance(claim, Mapping)]
    lines.extend(["", "## What the company believes"])
    if not claims:
        lines.append("_Nothing published yet._")
    for claim in claims:
        lines.append(f"- **{claim.get('claim_type', '')}** — {claim.get('claim_text', '')}")
        content = _human_source_content(
            dict(claim.get("citation") or {}), fallback_as_of=claim.get("as_of")
        )
        lines.append(f"  - Source: {content}")
        if claim.get("subject"):
            lines.append(
                f"  - About: {link(display_names_by_slug.get(claim.get('subject_slug'), ''), claim.get('subject_slug'))}"
            )
    if page.get("claims_truncated"):
        lines.append("> The list of claims is longer than this page shows.")

    if kind == "playbook":
        bindings = [row for row in (page.get("bindings") or []) if isinstance(row, Mapping)]
        lines.extend(["", "## Sources"])
        if not bindings:
            lines.append("_None._")
        for binding in bindings:
            lines.append(
                "- Source: "
                f"{_human_source_content(dict(binding.get('citation') or {}))}"
            )

    members = [member for member in (page.get("members") or []) if isinstance(member, Mapping)]
    if page.get("members") is not None:
        lines.extend(["", "## Members"])
        if not members:
            lines.append("_None._")
        for member in members:
            lines.append(
                f"- {link(member.get('display_name'), member.get('subject_slug'))} "
                f"({member.get('claim_count', 0)} claims)"
            )

    lines.extend(["", "## Links"])
    if kind == "playbook":
        used_by = [row for row in (page.get("used_by_brief") or []) if isinstance(row, Mapping)]
        lines.append("### Used by")
        if not used_by:
            lines.append("_None._")
        for row in used_by:
            lines.append(f"- {link(row.get('display_name'), row.get('subject_slug'))}")
    relationships = dict(page.get("relationships") or {})
    for title, key, arrow in (("Outgoing", "out", "→"), ("Incoming", "in", "←")):
        rows = [row for row in (relationships.get(key) or []) if isinstance(row, Mapping)]
        lines.append(f"### {title}")
        if not rows:
            lines.append("_None._")
        for row in rows:
            name = row.get("other_display_name")
            lines.append(
                f"- {row.get('relationship_type', '')} {arrow} "
                f"{link(name, slug_by_display_name.get(str(name or '').strip(), ''))}"
            )

    freshness = dict(page.get("freshness") or {})
    noun = "fact" if claims else "source"
    newest = freshness.get("newest_claim_as_of") or freshness.get("newest_source_as_of")
    oldest = freshness.get("oldest_claim_as_of") or freshness.get("oldest_source_as_of")
    lines.extend(
        [
            "",
            "## Freshness",
            f"- Newest {noun}: {_human_plain_date(newest) or 'none'}",
            f"- Oldest {noun}: {_human_plain_date(oldest) or 'none'}",
        ]
    )
    stale = [str(value) for value in (freshness.get("stale_claim_types") or [])]
    if stale:
        lines.append(
            "> Needs a fresh look — some facts are older than 30 days: " f"{', '.join(stale)}."
        )
    if freshness.get("stale_banner"):
        lines.append("> Needs a fresh look — some sources are older than 30 days.")

    invalidations = [
        row
        for row in (page.get("contradictions_and_invalidations") or [])
        if isinstance(row, Mapping)
    ]
    lines.extend(["", "## Contradictions on record"])
    if not invalidations:
        lines.append("_None on record._")
    for row in invalidations:
        when = _human_plain_date(row.get("invalidated_at")) or "an unknown date"
        lines.append(f"- {row.get('reason', '')} — {when}")

    unknowns = dict(page.get("unknowns") or {})
    unknown_types = [str(value) for value in (unknowns.get("claim_types") or [])]
    lines.extend(["", "## Known unknowns"])
    if not unknown_types:
        lines.append("_None._")
    else:
        for claim_type in unknown_types:
            lines.append(f"- {claim_type}")

    return "\n".join(lines) + "\n"
