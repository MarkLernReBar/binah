"""Per-corpus client vocabulary, read from fixture data instead of product code.

WHY THIS EXISTS
---------------
A client corpus is client material. The planner, the seeder and the manifest
builder are generic: they plan pages, write rows and read exports. What is NOT
generic is the client's own words and identifiers -- the brand printed in a page
body, the labeller keys every corpus row carries, the slug prefix, the hash salt
that makes a corpus identity, the export file and column names the manifest is
built from, and the client's own methodology pages.

Those live here as data, under ``fixtures/corpora/<corpus>.json``, so the
constitution's rule holds: client-specific behaviour belongs in configuration,
fixture data or docs, not in product logic. ``organization_knowledge.client_corpus``
imports no client name, and a second corpus is a second JSON file plus the slug a
caller passes.

The spec is validated on load and fails closed. A spec that is missing a field a
planner needs would otherwise KeyError in the middle of a plan, after the caller
had already decided a corpus was there to write.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

#: Where every corpus spec lives, relative to this module.
CORPORA_DIR = Path(__file__).resolve().parent / "fixtures" / "corpora"

#: The fields a planner or a seeder reads. A spec missing one is refused by name.
_REQUIRED_STRINGS = (
    "corpus",
    "brand",
    "manifest_dir",
    "manifest_build_version",
    "hash_salt",
    "slug_prefix",
)
_REQUIRED_IDENTITY_KEYS = (
    "provider_key",
    "object_type",
    "claim_type",
    "authority_key",
    "publisher_key",
    "compiler_key",
    "author_ref",
)


class CorpusSpecError(ValueError):
    """A corpus spec is missing or malformed. Never silently defaulted."""


@dataclass(frozen=True)
class ConceptSpec:
    """One of the client's own methodology pages, as unformatted text.

    ``title`` and ``definition`` may carry a single ``{brand}`` placeholder; it is
    formatted with the spec's brand when the page is planned, so the client's
    words stay in the data while what they say about the client stays accurate.
    """

    key: str
    title: str
    definition: str


@dataclass(frozen=True)
class CorpusSpec:
    """Everything about one corpus that is true of the client rather than of code."""

    corpus: str
    brand: str
    manifest_dir: str
    manifest_build_version: str
    hash_salt: str
    slug_prefix: str
    provider_key: str
    object_type: str
    claim_type: str
    authority_key: str
    publisher_key: str
    compiler_key: str
    author_ref: str
    concepts: tuple[ConceptSpec, ...]
    manifest_sources: Mapping[str, Any]
    manifest_columns: Mapping[str, str]


def _require(data: Mapping[str, Any], key: str, *, where: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise CorpusSpecError(f"{where} is missing a non-empty {key!r}")
    return value


def load_corpus_spec(corpus: str, *, root: Path | None = None) -> CorpusSpec:
    """Read ``fixtures/corpora/<corpus>.json`` and validate it.

    An unknown slug is a refusal, not an empty spec: a caller that mistypes a
    corpus must not fall back to a corpus whose rows it did not intend to write.
    """

    slug = str(corpus or "").strip().lower()
    if not slug:
        raise CorpusSpecError("a corpus slug is required")
    if not slug.replace("-", "").replace("_", "").isalnum():
        raise CorpusSpecError(f"corpus slug {corpus!r} is not a plain identifier")
    base = Path(root) if root is not None else CORPORA_DIR
    path = base / f"{slug}.json"
    if not path.is_file():
        available = sorted(item.stem for item in base.glob("*.json"))
        raise CorpusSpecError(
            f"no corpus spec at {path}"
            + (f"; available corpora: {', '.join(available)}" if available else "")
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CorpusSpecError(f"cannot read corpus spec {path}: {exc}") from exc
    if not isinstance(data, Mapping):
        raise CorpusSpecError(f"corpus spec {path} must be a JSON object")
    where = f"corpus spec {path.name}"
    values = {key: _require(data, key, where=where) for key in _REQUIRED_STRINGS}
    if values["corpus"] != slug:
        raise CorpusSpecError(
            f"{where} declares corpus {values['corpus']!r}; the slug it was loaded as is {slug!r}"
        )
    values.pop("corpus")
    identity = data.get("identity")
    if not isinstance(identity, Mapping):
        raise CorpusSpecError(f"{where} is missing an 'identity' object")
    identity_values = {
        key: _require(identity, key, where=f"{where} identity") for key in _REQUIRED_IDENTITY_KEYS
    }
    concepts_data = data.get("concepts")
    if not isinstance(concepts_data, list) or not concepts_data:
        raise CorpusSpecError(f"{where} is missing a non-empty 'concepts' list")
    concepts: list[ConceptSpec] = []
    for entry in concepts_data:
        if not isinstance(entry, Mapping):
            raise CorpusSpecError(f"{where} has a concept that is not an object")
        concepts.append(
            ConceptSpec(
                key=_require(entry, "key", where=f"{where} concept"),
                title=_require(entry, "title", where=f"{where} concept"),
                definition=_require(entry, "definition", where=f"{where} concept"),
            )
        )
    sources = data.get("manifest_sources")
    if not isinstance(sources, Mapping) or not sources:
        raise CorpusSpecError(f"{where} is missing a non-empty 'manifest_sources' object")
    columns = data.get("manifest_columns")
    if not isinstance(columns, Mapping):
        raise CorpusSpecError(f"{where} is missing a 'manifest_columns' object")
    return CorpusSpec(
        corpus=slug,
        concepts=tuple(concepts),
        manifest_sources=dict(sources),
        manifest_columns={str(key): str(value) for key, value in columns.items()},
        **values,
        **identity_values,
    )
