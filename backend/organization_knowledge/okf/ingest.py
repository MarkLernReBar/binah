"""OKF drop ingest lane: external drops become PROPOSALS, never truth.

A drop is an OKF directory or zip whose documents are admitted one candidate
per document through the existing ``derivation.compile_candidate`` seam
(``compiler_key="okf_ingest"``). This module is an **evidence provider**, not a
pipeline: it feeds intake evidence and candidate proposals into the reviewed
acceptance path and never crosses it. Binding rules this module enforces and
``tests/test_okf_ingest.py`` proves:

1. Tenant binding comes from the authenticated request context only. Nothing
   in a drop can select, grant or publish anything: declared organization ids
   are preserved as metadata, and source refs resolve inside the caller's
   organization or the drop is refused.
2. Parsing is not acceptance. Ingest writes intake revisions, candidates and
   candidate-input links; zero accepted rows exist afterwards.
3. Imported verification is a publisher assertion. ``trust``/``verified``
   fields land verbatim as claim attributes at triage and can never create a
   local approval.
4. Admits are idempotent. Identity is the document content hash end to end
   (publish key, compile key, input integrity hashes), so identical bytes
   re-ingested produce no duplicate candidate, revision or input row.
5. Parsing is bounded and fail-loud. Size/depth/count caps live in the bundle
   reader and the profile loader; every refusal is a typed
   ``OkfProfileError`` subclass, never a swallow.
"""

from __future__ import annotations

import hashlib
import io
import os
import stat
import uuid
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

from django.db import transaction

from tenancy.connection_manager import current_tenant_db_alias

from ..derivation import compile_candidate
from ..models import AcceptedKnowledgeRevision, KnowledgeCandidateInput
from ..services import (
    KnowledgeRequestContext,
    _bind_database_scope,
    publish,
)
from .profile import (
    OKF_CLAIM_EPISTEMIC_CLASS,
    OKF_DOCUMENT_OBJECT_TYPE,
    OKF_INGEST_COMPILER_KEY,
    OKF_INGEST_COMPILER_VERSION,
    OKF_INGEST_PROVIDER_KEY,
    OKF_MAX_BUNDLE_BYTES,
    OKF_MAX_BUNDLE_ENTRIES,
    OKF_MAX_BUNDLE_PATH,
    OKF_MAX_DOCUMENT_BYTES,
    OkfBoundExceeded,
    OkfDocumentFields,
    OkfMalformedDocument,
    OkfSourceIntegrityError,
    OkfSourceRef,
    OkfSourceUnresolved,
    OkfReplayMismatch,
    build_intake_payload,
    compile_okf_document,
    normalize_okf_version,
    observed_at_for,
    parse_frontmatter_yaml,
    validate_frontmatter,
)

__all__ = [
    "OkfBundle",
    "OkfBundleDocument",
    "OkfDocument",
    "OkfResolvedSource",
    "ingest_okf_drop",
    "parse_okf_document",
    "read_okf_drop",
    "read_bundle_zip_bytes",
    "split_document_text",
]

INDEX_FILENAME = "index.md"
DOCUMENT_SUFFIX = ".md"
#: ``sources[]`` entries carry no role in the pinned subset; every admitted
#: input is a supporting input of its candidate.
SUPPORTING_ROLE = "supporting"


# --- bundle documents --------------------------------------------------------


@dataclass(frozen=True)
class OkfBundleDocument:
    """One bundle member preserved exactly as it arrived."""

    bundle_path: str
    raw: bytes


@dataclass(frozen=True)
class OkfBundle:
    """A parsed drop: its documents plus preserved bundle-level metadata."""

    documents: tuple[OkfBundleDocument, ...]
    index_frontmatter: Mapping[str, Any]
    entry_count: int
    total_bytes: int


@dataclass(frozen=True)
class OkfDocument:
    """One validated document: preserved bytes, fields and body text."""

    bundle_path: str
    raw_bytes: bytes
    content_hash: str
    original_text: str
    body: str
    frontmatter: Mapping[str, Any]
    fields: OkfDocumentFields


@dataclass(frozen=True)
class OkfResolvedSource:
    """One ``sources[]`` ref resolved under the caller's organization."""

    ref: OkfSourceRef
    accepted_revision_id: str
    accepted_candidate_id: str
    accepted_candidate_hash: str
    role: str = SUPPORTING_ROLE


# --- bounded bundle reading (rule 5) -----------------------------------------


def _safe_bundle_path(raw_name: str) -> str:
    name = str(raw_name or "").strip()
    if not name:
        raise OkfMalformedDocument("OKF bundle entry has an empty path")
    if "\x00" in name or "\\" in name or ":" in name:
        raise OkfMalformedDocument(
            f"OKF bundle entry path {name!r} is not a plain relative POSIX path"
        )
    if name.startswith("/"):
        raise OkfMalformedDocument(f"OKF bundle entry path {name!r} must be relative")
    path = PurePosixPath(name)
    parts = [part for part in path.parts if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise OkfMalformedDocument(
            f"OKF bundle entry path {name!r} escapes the bundle root"
        )
    normalized = "/".join(parts)
    if len(normalized) > OKF_MAX_BUNDLE_PATH:
        raise OkfBoundExceeded(
            f"OKF bundle entry path exceeds the {OKF_MAX_BUNDLE_PATH}-character bound"
        )
    return normalized


def _checked_bytes(raw: bytes, *, label: str, total: int) -> int:
    if len(raw) > OKF_MAX_DOCUMENT_BYTES:
        raise OkfBoundExceeded(
            f"{label} exceeds the {OKF_MAX_DOCUMENT_BYTES}-byte per-entry bound"
        )
    running = total + len(raw)
    if running > OKF_MAX_BUNDLE_BYTES:
        raise OkfBoundExceeded(
            f"OKF bundle exceeds the {OKF_MAX_BUNDLE_BYTES}-byte total bound"
        )
    return running


def read_bundle_dir(path: str | Path) -> OkfBundle:
    """Read an OKF directory drop with hard entry and byte caps."""

    root = Path(path)
    if not root.exists():
        raise OkfMalformedDocument(f"OKF drop {root} does not exist")
    if not root.is_dir():
        raise OkfMalformedDocument(f"OKF drop {root} is not a directory")
    entries: list[OkfBundleDocument] = []
    index_frontmatter: dict[str, Any] = {}
    total = 0
    count = 0
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            count += 1
            if count > OKF_MAX_BUNDLE_ENTRIES:
                raise OkfBoundExceeded(
                    f"OKF bundle exceeds the {OKF_MAX_BUNDLE_ENTRIES}-entry bound"
                )
            file_path = Path(dirpath) / name
            if file_path.is_symlink():
                raise OkfMalformedDocument(
                    f"{file_path}: symlinks are not accepted in an OKF drop"
                )
            if not file_path.is_file():
                raise OkfMalformedDocument(
                    f"{file_path}: OKF bundles may only contain regular files"
                )
            bundle_path = _safe_bundle_path(file_path.relative_to(root).as_posix())
            raw = file_path.read_bytes()
            total = _checked_bytes(raw, label=bundle_path, total=total)
            if bundle_path == INDEX_FILENAME:
                index_frontmatter = _parse_index(raw, bundle_path=bundle_path)
                continue
            if not bundle_path.endswith(DOCUMENT_SUFFIX):
                # Forward-compatible bundles carry machine manifests and other
                # non-document files. They are counted and bounded above but are
                # not admitted as knowledge.
                continue
            entries.append(OkfBundleDocument(bundle_path=bundle_path, raw=raw))
    return OkfBundle(
        documents=tuple(entries),
        index_frontmatter=index_frontmatter,
        entry_count=count,
        total_bytes=total,
    )


def read_bundle_zip(path: str | Path) -> OkfBundle:
    """Read an OKF zip drop, refusing traversal, links, encryption and bombs."""

    with zipfile.ZipFile(Path(path)) as archive:
        return _read_zip_archive(archive, label=str(path))


def read_bundle_zip_bytes(data: bytes, *, name: str = "drop.zip") -> OkfBundle:
    """Read an in-memory OKF zip drop under the same bounds as a filesystem zip."""

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return _read_zip_archive(archive, label=name)


def _read_zip_archive(archive: zipfile.ZipFile, *, label: str) -> OkfBundle:
    infos = [info for info in archive.infolist() if not info.is_dir()]
    if len(infos) > OKF_MAX_BUNDLE_ENTRIES:
        raise OkfBoundExceeded(
            f"{label}: OKF bundle exceeds the {OKF_MAX_BUNDLE_ENTRIES}-entry bound"
        )
    entries: list[OkfBundleDocument] = []
    index_frontmatter: dict[str, Any] = {}
    total = 0
    for info in sorted(infos, key=lambda item: item.filename):
        bundle_path = _safe_bundle_path(info.filename)
        if info.flag_bits & 0x1:
            raise OkfMalformedDocument(f"{label}: {bundle_path} is an encrypted zip entry")
        if stat.S_ISLNK(info.external_attr >> 16):
            raise OkfMalformedDocument(
                f"{label}: {bundle_path} is a symlink; OKF bundles contain regular files only"
            )
        if info.file_size > OKF_MAX_DOCUMENT_BYTES:
            raise OkfBoundExceeded(
                f"{label}: {bundle_path} exceeds the {OKF_MAX_DOCUMENT_BYTES}-byte per-entry bound"
            )
        with archive.open(info) as handle:
            # Bounded read: a lying header must not stream past the per-entry cap.
            raw = handle.read(OKF_MAX_DOCUMENT_BYTES + 1)
        total = _checked_bytes(raw, label=f"{label}: {bundle_path}", total=total)
        if bundle_path == INDEX_FILENAME:
            index_frontmatter = _parse_index(raw, bundle_path=bundle_path)
            continue
        if not bundle_path.endswith(DOCUMENT_SUFFIX):
            continue
        entries.append(OkfBundleDocument(bundle_path=bundle_path, raw=raw))
    return OkfBundle(
        documents=tuple(entries),
        index_frontmatter=index_frontmatter,
        entry_count=len(infos),
        total_bytes=total,
    )


def _parse_index(raw: bytes, *, bundle_path: str) -> dict[str, Any]:
    """Preserve index frontmatter verbatim; pin its declared version when present."""

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise OkfMalformedDocument(f"{bundle_path} must be UTF-8 text") from exc
    if not text.startswith("---"):
        return {}
    frontmatter_raw, _ = split_document_text(text, bundle_path=bundle_path)
    mapping = parse_frontmatter_yaml(frontmatter_raw, bundle_path=bundle_path)
    if "okf_version" in mapping:
        normalize_okf_version(mapping["okf_version"])
    return mapping


def read_okf_drop(source: Any) -> OkfBundle:
    """Read an OKF drop from a directory path, a zip path, or raw zip bytes."""

    if isinstance(source, (bytes, bytearray)):
        return read_bundle_zip_bytes(bytes(source))
    path = Path(source)
    if path.is_dir():
        return read_bundle_dir(path)
    if path.is_file() and zipfile.is_zipfile(path):
        return read_bundle_zip(path)
    if path.is_file():
        raise OkfMalformedDocument(f"{path}: an OKF drop is a directory or a zip bundle")
    raise OkfMalformedDocument(f"{path}: OKF drop does not exist")


# --- document parsing --------------------------------------------------------


def split_document_text(text: str, *, bundle_path: str) -> tuple[str, str]:
    """Split ``---`` YAML frontmatter from the body, preserving the body bytes."""

    first_newline = text.find("\n")
    if first_newline == -1 or text[:first_newline].strip() != "---":
        raise OkfMalformedDocument(
            f"{bundle_path}: document must open with a '---' YAML frontmatter line"
        )
    block_start = first_newline + 1
    offset = block_start
    while True:
        next_newline = text.find("\n", offset)
        line_end = len(text) if next_newline == -1 else next_newline
        if text[offset:line_end].strip() == "---":
            body_start = len(text) if next_newline == -1 else next_newline + 1
            return text[block_start:offset], text[body_start:]
        if next_newline == -1:
            raise OkfMalformedDocument(
                f"{bundle_path}: frontmatter block is not closed by a '---' line"
            )
        offset = next_newline + 1


def parse_okf_document(bundle_path: str, raw: bytes) -> OkfDocument:
    """Parse and validate one document; every refusal is a typed profile error."""

    safe_path = _safe_bundle_path(bundle_path)
    if len(raw) > OKF_MAX_DOCUMENT_BYTES:
        raise OkfBoundExceeded(
            f"{safe_path} exceeds the {OKF_MAX_DOCUMENT_BYTES}-byte per-entry bound"
        )
    if raw.startswith(b"\xef\xbb\xbf"):
        raise OkfMalformedDocument(
            f"{safe_path}: UTF-8 byte-order marks are not accepted; bytes must round-trip exactly"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise OkfMalformedDocument(f"{safe_path}: document must be UTF-8 text") from exc
    frontmatter_raw, body = split_document_text(text, bundle_path=safe_path)
    frontmatter = parse_frontmatter_yaml(frontmatter_raw, bundle_path=safe_path)
    fields = validate_frontmatter(frontmatter, bundle_path=safe_path)
    return OkfDocument(
        bundle_path=safe_path,
        raw_bytes=raw,
        content_hash=hashlib.sha256(raw).hexdigest(),
        original_text=text,
        body=body,
        frontmatter=frontmatter,
        fields=fields,
    )


# --- source resolution (rule 1: tenant-bound) --------------------------------


def _resolve_sources(
    context: KnowledgeRequestContext, refs: Sequence[OkfSourceRef]
) -> tuple[OkfResolvedSource, ...]:
    """Resolve ``sources[]`` against accepted rows in the caller's org only.

    The lookup filters on ``context.organization_id`` unconditionally: a source
    id that names any other organization resolves to nothing here and refuses
    the drop with a typed error. Nothing in the drop can widen that scope.
    """

    resolved: list[OkfResolvedSource] = []
    for ref in refs:
        try:
            revision_id = uuid.UUID(str(ref.id))
        except ValueError as exc:
            raise OkfSourceUnresolved(
                f"sources[].id {ref.id!r} is not an accepted revision in this "
                "organization; an OKF drop cannot reach outside its caller"
            ) from exc
        row = (
            AcceptedKnowledgeRevision.all_objects.filter(
                organization_id=context.organization_id,
                id=revision_id,
            )
            .select_related("candidate")
            .first()
        )
        if row is None:
            raise OkfSourceUnresolved(
                f"sources[].id {ref.id!r} is not an accepted revision in this "
                "organization; an OKF drop cannot reach outside its caller"
            )
        if row.candidate_hash != ref.content_hash:
            raise OkfSourceIntegrityError(
                f"sources[].content_hash for {ref.id!r} does not match the "
                "accepted row it names"
            )
        resolved.append(
            OkfResolvedSource(
                ref=ref,
                accepted_revision_id=str(row.id),
                accepted_candidate_id=str(row.candidate_id),
                accepted_candidate_hash=row.candidate_hash,
            )
        )
    return tuple(resolved)


def _link_inputs(
    context: KnowledgeRequestContext,
    *,
    candidate_id: str,
    sources: Sequence[OkfResolvedSource],
) -> list[dict[str, Any]]:
    """Create the candidate's input links idempotently (the integrity path).

    Mirrors ``reflection.propose_reflection``: a replay of identical bytes must
    land on the same links, and a mismatch between the recorded links and what
    the drop now resolves to is a typed refusal, never a silent rewrite.
    """

    expected = [
        {
            "accepted_revision_id": source.accepted_revision_id,
            "role": source.role,
            "integrity_hash": source.accepted_candidate_hash,
        }
        for source in sources
    ]
    existing = [
        {**item, "accepted_revision_id": str(item["accepted_revision_id"])}
        for item in KnowledgeCandidateInput.all_objects.filter(
            organization_id=context.organization_id,
            candidate_id=candidate_id,
        )
        .order_by("position")
        .values("accepted_revision_id", "role", "integrity_hash")
    ]
    if existing:
        if existing != expected:
            raise OkfReplayMismatch(
                "okf ingest replay resolved different inputs than the recorded links"
            )
        return _input_records(context, candidate_id=candidate_id)
    created: list[dict[str, Any]] = []
    for position, item in enumerate(expected):
        row = KnowledgeCandidateInput.all_objects.create(
            organization_id=context.organization_id,
            candidate_id=candidate_id,
            position=position,
            **item,
        )
        created.append(
            {
                "input_id": str(row.id),
                "accepted_revision_id": str(row.accepted_revision_id),
                "role": row.role,
                "position": row.position,
                "integrity_hash": row.integrity_hash,
            }
        )
    return created


def _input_records(
    context: KnowledgeRequestContext, *, candidate_id: str
) -> list[dict[str, Any]]:
    return [
        {
            "input_id": str(row.id),
            "accepted_revision_id": str(row.accepted_revision_id),
            "role": row.role,
            "position": row.position,
            "integrity_hash": row.integrity_hash,
        }
        for row in KnowledgeCandidateInput.all_objects.filter(
            organization_id=context.organization_id,
            candidate_id=candidate_id,
        ).order_by("position")
    ]


# --- admission (rules 2 and 3: proposals only) -------------------------------


def _admit_document(
    context: KnowledgeRequestContext, document: OkfDocument
) -> dict[str, Any]:
    fields = document.fields
    sources = _resolve_sources(context, fields.sources)
    observed_at, observed_at_source = observed_at_for(fields)
    intake_payload = build_intake_payload(
        bundle_path=document.bundle_path,
        original_text=document.original_text,
        content_hash=document.content_hash,
        frontmatter=document.frontmatter,
        body=document.body,
    )
    intake = publish(
        replace(
            context,
            request_id=f"{context.request_id}:okf-doc:{document.content_hash[:16]}",
        ),
        provider_key=OKF_INGEST_PROVIDER_KEY,
        object_type=OKF_DOCUMENT_OBJECT_TYPE,
        source_ref=f"okf-document:{document.content_hash}",
        payload=intake_payload,
        observed_at=observed_at,
        idempotency_key=f"{OKF_INGEST_COMPILER_KEY}:doc:{document.content_hash}",
    )
    candidate = compile_candidate(
        replace(
            context,
            request_id=f"{context.request_id}:okf-candidate:{document.content_hash[:16]}",
        ),
        source_revision_id=intake["revision_id"],
        compiler_key=OKF_INGEST_COMPILER_KEY,
        compiler_version=OKF_INGEST_COMPILER_VERSION,
        compiler_kind="deterministic",
        compiler=compile_okf_document,
        idempotency_key=f"{OKF_INGEST_COMPILER_KEY}:candidate:{document.content_hash}",
    )
    inputs = _link_inputs(context, candidate_id=candidate["candidate_id"], sources=sources)
    return {
        "bundle_path": document.bundle_path,
        "content_hash": document.content_hash,
        "observed_at": observed_at.isoformat(),
        "observed_at_source": observed_at_source,
        "revision_id": intake["revision_id"],
        "candidate_id": candidate["candidate_id"],
        "candidate_hash": candidate["candidate_hash"],
        "evidence_hash": candidate["evidence_hash"],
        "derivation_hash": candidate["derivation_hash"],
        "activates_knowledge": candidate["activates_knowledge"],
        "claim_type": fields.doc_type,
        "subject_ref": fields.subject_key,
        "epistemic_class": OKF_CLAIM_EPISTEMIC_CLASS,
        "claims": {
            "provenance": dict(fields.provenance),
            "trust": dict(fields.trust),
            "freshness": dict(fields.freshness),
        },
        "unknown_frontmatter": dict(fields.unknown_metadata),
        "inputs": inputs,
        "receipts": {
            "publish": intake["receipt"],
            "compile_candidate": candidate["receipt"],
        },
    }


def ingest_okf_drop(context: KnowledgeRequestContext, source: Any) -> dict[str, Any]:
    """Admit one OKF drop: one proposal per document, never accepted truth.

    Parsing and validation run before any write, and every write happens in one
    transaction, so a refused document leaves no partial admit behind. The
    caller's organization is the only tenant that can be written.
    """

    bundle = read_okf_drop(source)
    parsed = [
        parse_okf_document(document.bundle_path, document.raw)
        for document in sorted(bundle.documents, key=lambda item: item.bundle_path)
    ]
    if not parsed:
        raise OkfMalformedDocument("OKF drop contains no documents to admit")
    alias = current_tenant_db_alias()
    admitted: list[dict[str, Any]] = []
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        for document in parsed:
            admitted.append(_admit_document(context, document))
    return {
        "bundle": {
            "entry_count": bundle.entry_count,
            "document_count": len(parsed),
            "total_bytes": bundle.total_bytes,
            "index_frontmatter": dict(bundle.index_frontmatter),
        },
        "documents": admitted,
    }
