"""Pinned ``okf: 0.2`` intake profile: the contract of what ingest accepts.

The OKF ingest lane admits external knowledge drops as **proposals**. This
module owns the pinned profile subset (``schemas/okf-ingest.v1.schema.json``
is its machine-readable form) and the pure field mapping onto the existing
``derivation.compile_candidate`` seam. It performs no persistence and holds no
authority: everything here turns drop bytes into typed, bounded values.

Accepted per-document frontmatter (the pinned ``okf: 0.2`` subset):

- ``okf_version`` -- exactly ``0.2`` (string or YAML number form).
- ``title`` -- human title of the document.
- ``type`` -- document/claim type; maps to the candidate ``claim_type``.
- ``subject`` -- identity mapping with required ``key``: the wire
  ``subject_key`` (``wiki-subject-slugs.v1`` namespaces), carried verbatim so
  the identity round-trips exactly (``parse_subject_key`` /
  ``render_subject_key``).
- ``sources`` -- one or more ``{id, content_hash}`` refs naming the accepted
  rows the document derives from. Resolution against
  ``AcceptedKnowledgeRevision`` happens in ``ingest`` under the caller's
  organization only.
- ``provenance`` / ``trust`` / ``freshness`` -- optional blocks carried
  verbatim as CLAIMS on the candidate payload. They are publisher assertions:
  ``trust.verified`` can never create a local approval.

Unknown frontmatter keys are ignored forward-compatibly and preserved
verbatim; malformed required keys fail loud with a typed error. Nothing here
swallows an input error.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import jsonschema
import yaml
from yaml.events import AliasEvent

from ..services import KnowledgeServiceError

# --- pinned profile identity -------------------------------------------------

#: The only OKF envelope version this lane admits.
OKF_PROFILE_VERSION = "0.2"
#: ``compile_candidate`` identity for this lane.
OKF_INGEST_COMPILER_KEY = "okf_ingest"
OKF_INGEST_COMPILER_VERSION = "0.2"
OKF_INGEST_PROVIDER_KEY = "okf_ingest"
OKF_DOCUMENT_OBJECT_TYPE = "okf_document"
#: Imported verification is a publisher assertion, never local observation.
OKF_CLAIM_EPISTEMIC_CLASS = "asserted"
#: Deterministic fallback when a drop carries no time claim at all. Observed
#: time must be a pure function of the drop bytes (idempotent re-admits), so
#: the profile pins this epoch instead of reading the wall clock.
OKF_PROFILE_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
OKF_OBSERVED_AT_SOURCE_CLAIM = "claim"
OKF_OBSERVED_AT_SOURCE_EPOCH = "profile_epoch"

# --- bounds (bounded parsing, rule 5) ----------------------------------------

OKF_MAX_BUNDLE_ENTRIES = 100
OKF_MAX_BUNDLE_BYTES = 8 * 1024 * 1024
OKF_MAX_BUNDLE_PATH = 255
OKF_MAX_DOCUMENT_BYTES = 256 * 1024
OKF_MAX_FRONTMATTER_BYTES = 64 * 1024
OKF_MAX_SOURCES = 50
OKF_MAX_TITLE = 300
OKF_MAX_TYPE = 120
OKF_MAX_SUBJECT_KEY = 512
OKF_MAX_SOURCE_ID = 128
OKF_MAX_METADATA_DEPTH = 6
OKF_MAX_METADATA_NODES = 2000
OKF_MAX_METADATA_LIST = 200
OKF_MAX_METADATA_STRING = 8192
OKF_MAX_METADATA_KEY = 128
OKF_MAX_CLAIM_TEXT = 800

#: Top-level keys the pinned profile consumes. Everything else is unknown
#: metadata: ignored for semantics, preserved verbatim.
PROFILE_KEYS = frozenset(
    {"okf_version", "title", "type", "subject", "sources", "provenance", "trust", "freshness"}
)
CLAIM_BLOCK_KEYS = ("provenance", "trust", "freshness")
#: Time claims authoritative for intake ``observed_at``. Any other key
#: (``as_of``, ``stale_after``, ...) is preserved as a claim but never parsed.
AUTHORITATIVE_TIME_KEYS = ("observed_at", "published_at", "generated_at")

#: ``wiki-subject-slugs.v1`` namespaces: the five kinds of wire subject key.
SUBJECT_KEY_NAMESPACES = (
    "claim_type",
    "object_type",
    "entity",
    "playbook",
    "motion_brief",
    "article",
)
#: Namespaces whose key carries an object type segment (``entity:<T>:<R>``).
_SUBJECT_KEY_TYPED = frozenset({"entity"})

SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "okf-ingest.v1.schema.json"
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


def load_schema() -> dict[str, Any]:
    """Load the pinned accept-contract; a broken schema file fails loud at import."""

    import json

    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.validators.validator_for(schema).check_schema(schema)
    return schema


OKF_INGEST_SCHEMA = load_schema()


# --- typed errors (fail loud, never a swallow) -------------------------------


class OkfProfileError(KnowledgeServiceError):
    """Base refusal: an OKF drop was rejected by the pinned intake profile."""

    code = "okf_profile_error"


class OkfVersionError(OkfProfileError):
    """The drop declares an envelope version this lane does not pin."""

    code = "okf_version_unsupported"


class OkfMalformedDocument(OkfProfileError):
    """A required key is missing, ill-typed, or the document is not parseable."""

    code = "okf_malformed_document"


class OkfBoundExceeded(OkfProfileError):
    """A size, count or depth bound was hit; nothing was parsed further."""

    code = "okf_bound_exceeded"


class OkfSourceUnresolved(OkfProfileError):
    """A declared source is not an accepted revision in the caller's organization."""

    code = "okf_source_unresolved"


class OkfSourceIntegrityError(OkfProfileError):
    """A declared source content hash does not match the accepted row it names."""

    code = "okf_source_integrity"


class OkfReplayMismatch(OkfProfileError):
    """A re-admit of identical bytes resolves to different inputs than before."""

    code = "okf_replay_mismatch"


# --- bounded YAML frontmatter ------------------------------------------------


class _BoundedSafeLoader(yaml.SafeLoader):
    """Safe YAML with hard caps: no aliases, bounded depth and node count.

    ``yaml.safe_load`` alone is not bounded: alias documents expand during
    parse and deep nesting recurses before any post-parse walk could reject
    them. The caps live in the loader so the bound is enforced while parsing.
    """

    def compose_node(self, parent, index):  # noqa: D102 - pyyaml hook
        if self.check_event(AliasEvent):
            raise OkfMalformedDocument(
                "OKF frontmatter must not use YAML anchors or aliases"
            )
        self._okf_node_count += 1
        if self._okf_node_count > OKF_MAX_METADATA_NODES:
            raise OkfBoundExceeded(
                f"OKF frontmatter exceeds the {OKF_MAX_METADATA_NODES}-node bound"
            )
        self._okf_depth += 1
        try:
            if self._okf_depth > OKF_MAX_METADATA_DEPTH:
                raise OkfBoundExceeded(
                    f"OKF frontmatter exceeds the {OKF_MAX_METADATA_DEPTH}-level depth bound"
                )
            return super().compose_node(parent, index)
        finally:
            self._okf_depth -= 1

    def __init__(self, stream):  # noqa: D107 - pyyaml hook
        super().__init__(stream)
        self._okf_depth = 0
        self._okf_node_count = 0


def parse_frontmatter_yaml(raw: str, *, bundle_path: str) -> dict[str, Any]:
    """Parse one frontmatter block into a bounded, JSON-shaped mapping."""

    if len(raw.encode("utf-8", errors="replace")) > OKF_MAX_FRONTMATTER_BYTES:
        raise OkfBoundExceeded(
            f"{bundle_path}: frontmatter exceeds the {OKF_MAX_FRONTMATTER_BYTES}-byte bound"
        )
    try:
        loaded = yaml.load(raw, Loader=_BoundedSafeLoader)
    except OkfProfileError:
        raise
    except yaml.YAMLError as exc:
        raise OkfMalformedDocument(f"{bundle_path}: frontmatter is not valid YAML: {exc}") from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, Mapping):
        raise OkfMalformedDocument(f"{bundle_path}: frontmatter must be a YAML mapping")
    return _bounded_mapping(loaded, bundle_path=bundle_path, path="frontmatter")


def _bounded_mapping(value: Mapping, *, bundle_path: str, path: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for raw_key in value:
        if isinstance(raw_key, bool) or not isinstance(raw_key, (str, int, float)):
            raise OkfMalformedDocument(
                f"{bundle_path}: {path} keys must be scalar strings"
            )
        key = str(raw_key)
        if not key.strip():
            raise OkfMalformedDocument(f"{bundle_path}: {path} contains an empty key")
        if len(key) > OKF_MAX_METADATA_KEY:
            raise OkfBoundExceeded(
                f"{bundle_path}: {path}.{key[:40]} exceeds the {OKF_MAX_METADATA_KEY}-character key bound"
            )
        out[key] = _bounded_value(value[raw_key], bundle_path=bundle_path, path=f"{path}.{key}")
    return out


def _bounded_value(value: Any, *, bundle_path: str, path: str) -> Any:
    if isinstance(value, Mapping):
        return _bounded_mapping(value, bundle_path=bundle_path, path=path)
    if isinstance(value, (list, tuple)):
        if len(value) > OKF_MAX_METADATA_LIST:
            raise OkfBoundExceeded(
                f"{bundle_path}: {path} exceeds the {OKF_MAX_METADATA_LIST}-item list bound"
            )
        return [
            _bounded_value(item, bundle_path=bundle_path, path=f"{path}[{index}]")
            for index, item in enumerate(value)
        ]
    if isinstance(value, str):
        if len(value) > OKF_MAX_METADATA_STRING:
            raise OkfBoundExceeded(
                f"{bundle_path}: {path} exceeds the {OKF_MAX_METADATA_STRING}-character value bound"
            )
        return value
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise OkfMalformedDocument(
                f"{bundle_path}: {path} must not use non-finite YAML numbers"
            )
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise OkfMalformedDocument(
        f"{bundle_path}: {path} uses an unsupported YAML scalar ({type(value).__name__})"
    )


# --- subject identity (reversible) -------------------------------------------


@dataclass(frozen=True)
class SubjectIdentity:
    """One wire subject key parsed reversibly into its namespace parts."""

    namespace: str
    object_type: str
    ref: str

    @property
    def key(self) -> str:
        return render_subject_key(self)


def parse_subject_key(value: str) -> SubjectIdentity:
    """Parse a ``wiki-subject-slugs.v1`` wire key; exact inverse of the render."""

    raw = str(value or "").strip()
    if not raw:
        raise OkfMalformedDocument("subject.key must contain a non-whitespace value")
    if len(raw) > OKF_MAX_SUBJECT_KEY:
        raise OkfBoundExceeded(
            f"subject.key exceeds the {OKF_MAX_SUBJECT_KEY}-character bound"
        )
    if raw != raw.strip() or "\n" in raw or "\t" in raw:
        raise OkfMalformedDocument("subject.key must be a single trimmed token")
    parts = raw.split(":")
    namespace = parts[0]
    if namespace not in SUBJECT_KEY_NAMESPACES:
        raise OkfMalformedDocument(
            "subject.key namespace must be one of " + ", ".join(SUBJECT_KEY_NAMESPACES)
        )
    if namespace in _SUBJECT_KEY_TYPED:
        if len(parts) < 3 or not parts[1].strip():
            raise OkfMalformedDocument(
                f"subject.key of namespace {namespace} must be {namespace}:<object_type>:<ref>"
            )
        return SubjectIdentity(
            namespace=namespace,
            object_type=parts[1],
            ref=":".join(parts[2:]),
        )
    if len(parts) < 2:
        raise OkfMalformedDocument(
            f"subject.key of namespace {namespace} must be {namespace}:<ref>"
        )
    return SubjectIdentity(
        namespace=namespace,
        object_type="",
        ref=":".join(parts[1:]),
    )


def render_subject_key(identity: SubjectIdentity) -> str:
    """Inverse of :func:`parse_subject_key`; the original key comes back exact."""

    if identity.namespace in _SUBJECT_KEY_TYPED:
        return f"{identity.namespace}:{identity.object_type}:{identity.ref}"
    return f"{identity.namespace}:{identity.ref}"


# --- the pinned document profile ---------------------------------------------


@dataclass(frozen=True)
class OkfSourceRef:
    """One ``sources[]`` entry: an accepted-row id plus its content hash."""

    id: str
    content_hash: str
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OkfDocumentFields:
    """Validated ``okf: 0.2`` frontmatter, ready to map onto candidate fields."""

    okf_version: str
    title: str
    doc_type: str
    subject: SubjectIdentity
    sources: tuple[OkfSourceRef, ...]
    provenance: Mapping[str, Any]
    trust: Mapping[str, Any]
    freshness: Mapping[str, Any]
    unknown_metadata: Mapping[str, Any]

    @property
    def subject_key(self) -> str:
        return self.subject.key


def normalize_okf_version(value: Any) -> str:
    """Return the pinned version string or refuse; no other version is admitted."""

    if isinstance(value, bool):
        raise OkfVersionError("okf_version must be 0.2")
    if isinstance(value, (int, float)):
        normalized = f"{value:g}"
    else:
        normalized = str(value or "").strip()
    if normalized != OKF_PROFILE_VERSION:
        raise OkfVersionError(
            f"okf_version {normalized!r} is not pinned by this lane; expected {OKF_PROFILE_VERSION}"
        )
    return OKF_PROFILE_VERSION


def validate_frontmatter(
    mapping: Mapping[str, Any], *, bundle_path: str
) -> OkfDocumentFields:
    """Validate one bounded frontmatter mapping against the pinned subset."""

    if not isinstance(mapping, Mapping):
        raise OkfMalformedDocument(f"{bundle_path}: frontmatter must be a mapping")
    missing = [key for key in ("okf_version", "title", "type", "subject", "sources") if key not in mapping]
    if missing:
        raise OkfMalformedDocument(
            f"{bundle_path}: frontmatter is missing required keys: " + ", ".join(missing)
        )
    # The version pin outranks the schema: an unpinned envelope is refused as
    # OkfVersionError, not folded into a generic structural complaint.
    version = normalize_okf_version(mapping["okf_version"])
    _validate_against_schema(mapping, bundle_path=bundle_path)
    title = _bounded_text(mapping["title"], name="title", limit=OKF_MAX_TITLE, bundle_path=bundle_path)
    doc_type = _bounded_text(mapping["type"], name="type", limit=OKF_MAX_TYPE, bundle_path=bundle_path)
    subject = _validate_subject(mapping["subject"], bundle_path=bundle_path)
    sources = _validate_sources(mapping["sources"], bundle_path=bundle_path)
    blocks = {
        key: _validate_block(mapping.get(key, {}), key=key, bundle_path=bundle_path)
        for key in CLAIM_BLOCK_KEYS
    }
    unknown = {key: value for key, value in mapping.items() if key not in PROFILE_KEYS}
    return OkfDocumentFields(
        okf_version=version,
        title=title,
        doc_type=doc_type,
        subject=subject,
        sources=sources,
        provenance=blocks["provenance"],
        trust=blocks["trust"],
        freshness=blocks["freshness"],
        unknown_metadata=unknown,
    )


def _validate_against_schema(mapping: Mapping[str, Any], *, bundle_path: str) -> None:
    """Structural contract check against ``schemas/okf-ingest.v1.schema.json``."""

    validator = jsonschema.validators.validator_for(OKF_INGEST_SCHEMA)(OKF_INGEST_SCHEMA)
    for error in validator.iter_errors(mapping):
        path = ".".join(str(item) for item in error.absolute_path)
        raise OkfMalformedDocument(
            f"{bundle_path}: frontmatter {path or '<root>'}: {error.message}"
        )


def _bounded_text(value: Any, *, name: str, limit: int, bundle_path: str) -> str:
    if not isinstance(value, str):
        raise OkfMalformedDocument(f"{bundle_path}: {name} must be a string")
    text = value.strip()
    if not text:
        raise OkfMalformedDocument(f"{bundle_path}: {name} must contain a non-whitespace value")
    if len(text) > limit:
        raise OkfBoundExceeded(f"{bundle_path}: {name} exceeds the {limit}-character bound")
    return text


def _validate_subject(value: Any, *, bundle_path: str) -> SubjectIdentity:
    if not isinstance(value, Mapping):
        raise OkfMalformedDocument(
            f"{bundle_path}: subject must be a mapping with a subject_key under 'key'"
        )
    if "key" not in value:
        raise OkfMalformedDocument(f"{bundle_path}: subject.key is required")
    raw = value["key"]
    if not isinstance(raw, str):
        raise OkfMalformedDocument(f"{bundle_path}: subject.key must be a string")
    return parse_subject_key(raw)


def _validate_sources(value: Any, *, bundle_path: str) -> tuple[OkfSourceRef, ...]:
    if not isinstance(value, (list, tuple)):
        raise OkfMalformedDocument(f"{bundle_path}: sources must be a list")
    if not value:
        raise OkfMalformedDocument(
            f"{bundle_path}: sources must name at least one accepted input"
        )
    if len(value) > OKF_MAX_SOURCES:
        raise OkfBoundExceeded(
            f"{bundle_path}: sources exceeds the {OKF_MAX_SOURCES}-entry bound"
        )
    refs: list[OkfSourceRef] = []
    seen: set[str] = set()
    for index, entry in enumerate(value):
        if not isinstance(entry, Mapping):
            raise OkfMalformedDocument(f"{bundle_path}: sources[{index}] must be a mapping")
        source_id = entry.get("id")
        content_hash = entry.get("content_hash")
        if not isinstance(source_id, str) or not source_id.strip():
            raise OkfMalformedDocument(
                f"{bundle_path}: sources[{index}].id must be a non-empty string"
            )
        source_id = source_id.strip()
        if len(source_id) > OKF_MAX_SOURCE_ID:
            raise OkfBoundExceeded(
                f"{bundle_path}: sources[{index}].id exceeds the {OKF_MAX_SOURCE_ID}-character bound"
            )
        if not isinstance(content_hash, str) or not _SHA256_HEX.fullmatch(content_hash):
            raise OkfMalformedDocument(
                f"{bundle_path}: sources[{index}].content_hash must be a sha256 hex digest"
            )
        if source_id in seen:
            raise OkfMalformedDocument(
                f"{bundle_path}: sources[{index}] repeats source id {source_id!r}"
            )
        seen.add(source_id)
        extra = {
            key: entry[key]
            for key in entry
            if key not in {"id", "content_hash"}
        }
        refs.append(OkfSourceRef(id=source_id, content_hash=content_hash, extra=extra))
    return tuple(refs)


def _validate_block(value: Any, *, key: str, bundle_path: str) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise OkfMalformedDocument(f"{bundle_path}: {key} must be a mapping")
    return dict(value)


# --- time claims -------------------------------------------------------------


def observed_at_for(fields: OkfDocumentFields) -> tuple[datetime, str]:
    """Derive intake ``observed_at`` deterministically from the drop's own claims.

    ``observed_at`` must be a pure function of the drop bytes: ``publish`` and
    ``compile_candidate`` are replayed by content hash, so a wall-clock value
    would break every re-admit. An authoritative time claim (ISO-8601, offset
    required; ``YYYY-MM-DD`` reads as UTC midnight) wins; a malformed claim
    fails loud; no claim at all falls back to the pinned profile epoch, and the
    choice is returned as the second element for the derivation record.
    """

    for block in (fields.freshness, fields.provenance):
        for key in AUTHORITATIVE_TIME_KEYS:
            if key not in block:
                continue
            return _parse_time_claim(block[key], claim=f"{key}"), OKF_OBSERVED_AT_SOURCE_CLAIM
    return OKF_PROFILE_EPOCH, OKF_OBSERVED_AT_SOURCE_EPOCH


def _parse_time_claim(value: Any, *, claim: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    elif isinstance(value, str):
        text = value.strip()
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise OkfMalformedDocument(
                f"{claim} must be an ISO-8601 timestamp, got {text!r}"
            ) from exc
    else:
        raise OkfMalformedDocument(f"{claim} must be an ISO-8601 timestamp")
    if parsed.tzinfo is None:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value).strip()):
            return datetime(parsed.year, parsed.month, parsed.day, tzinfo=timezone.utc)
        raise OkfMalformedDocument(f"{claim} must carry a UTC offset")
    return parsed


# --- candidate field mapping -------------------------------------------------


def build_intake_payload(
    *,
    bundle_path: str,
    original_text: str,
    content_hash: str,
    frontmatter: Mapping[str, Any],
    body: str,
) -> dict[str, Any]:
    """Preserved-bytes intake payload: the drop exactly as it arrived.

    The original bytes live here (``document.original_text`` is the exact UTF-8
    text; ``content_hash`` pins it), together with the verbatim normalized
    frontmatter and bundle-relative path. ``evidence`` is what triage reads
    from a source revision payload.
    """

    quote = body.strip().splitlines()[0][:600] if body.strip() else ""
    return {
        "schema_version": "okf_ingest.v1",
        "okf_version": OKF_PROFILE_VERSION,
        "document": {
            "bundle_path": bundle_path,
            "content_hash": content_hash,
            "byte_length": len(original_text.encode("utf-8")),
            "original_text": original_text,
        },
        "frontmatter": dict(frontmatter),
        "body": body,
        "evidence": [
            {
                "source_type": OKF_INGEST_PROVIDER_KEY,
                "quote": quote,
                "locator": {"bundle_path": bundle_path, "content_hash": content_hash},
            }
        ],
    }


def claim_text(*, title: str, body: str) -> str:
    """The claim wording triage shows: the document's own first paragraph."""

    for line in body.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped[:OKF_MAX_CLAIM_TEXT]
    return title[:OKF_MAX_CLAIM_TEXT]


def compile_okf_document(request: Mapping[str, Any]) -> dict[str, Any]:
    """Candidate compiler for the OKF ingest lane (pure in the intake payload).

    Deliberately closed over ``compile_candidate``'s output schema: no
    authority-bearing field is produced here. ``trust``/``verified`` style
    fields land verbatim under ``payload["claims"]`` as publisher assertions,
    which is exactly why they cannot become a local approval.
    """

    payload = request.get("payload")
    if not isinstance(payload, Mapping):
        raise OkfMalformedDocument("okf ingest compiler requires an intake payload")
    document = payload.get("document")
    if not isinstance(document, Mapping):
        raise OkfMalformedDocument("okf ingest intake payload is missing document identity")
    bundle_path = str(document.get("bundle_path") or "")
    content_hash = str(document.get("content_hash") or "")
    body = str(payload.get("body") or "")
    fields = validate_frontmatter(payload.get("frontmatter"), bundle_path=bundle_path or "document")
    sources = [
        {"id": ref.id, "content_hash": ref.content_hash, "extra": dict(ref.extra)}
        for ref in fields.sources
    ]
    return {
        "claim_type": fields.doc_type,
        "subject_ref": fields.subject_key,
        "payload": {
            "text": claim_text(title=fields.title, body=body),
            "title": fields.title,
            "okf_version": fields.okf_version,
            "claims": {
                "provenance": dict(fields.provenance),
                "trust": dict(fields.trust),
                "freshness": dict(fields.freshness),
            },
            "document": {
                "bundle_path": bundle_path,
                "content_hash": content_hash,
            },
            "sources": sources,
            "unknown_frontmatter": dict(fields.unknown_metadata),
        },
        "anchor_refs": [],
        "context_dimensions": {},
        "epistemic_class": OKF_CLAIM_EPISTEMIC_CLASS,
        "derivation": {
            "okf_profile_version": fields.okf_version,
            "compiler_version": OKF_INGEST_COMPILER_VERSION,
            "document": {"bundle_path": bundle_path, "content_hash": content_hash},
            "subject_key": fields.subject_key,
            "sources": [
                {"id": ref.id, "content_hash": ref.content_hash} for ref in fields.sources
            ],
        },
        "compiler_receipt_ref": f"{OKF_INGEST_COMPILER_KEY}:{bundle_path}:{content_hash}",
    }
