"""Per-client data for a Brain migration, kept as data and not as code.

A migration contract names its client (``client: <slug>``). What is true of that one client
(its known gap pages, the typed links between its pages, the wording its legacy sources use,
and the provenance of a document it imports) lives in ``fixtures/<client>/<name>.yaml``. The
extractors, the gap filler and the runner stay client-neutral and read it through
:func:`load_client_fixture`.

A client with no fixture file gets no client pages and no typed links from that file. It is
never given another client's data.

**Where the fixtures are read from.** This package ships no client fixtures: a client's
fixtures are its data. :data:`FIXTURE_ROOT` is the packaged location a synthetic fixture may
use, and an operator who names a corpus with ``BINAH_IMPORT_CORPUS_ROOT`` (see
:mod:`organization_knowledge.migration.import_source`) has fixtures read from
``<corpus>/fixtures`` instead -- that root alone, never the packaged tree, so a stale packaged
fixture cannot shadow the operator's and the two cannot be silently mixed.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from .import_source import ImportSourceError, corpus_fixture_root

#: The packaged fixture directory: a synthetic or bundled fixture lives here. A client's own
#: fixtures live in the operator's corpus, not in this tree.
FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures"

_CLIENT_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9_]{0,63}$")


class ClientFixtureError(ValueError):
    """A client fixture exists but is not valid."""


def fixture_root() -> Path:
    """The directory fixtures are read from: the operator's corpus, or the packaged one.

    A misconfigured corpus is refused rather than falling back to the packaged tree: a run that
    silently read a different directory than the operator named would import the wrong
    client's data and look successful.
    """

    try:
        corpus = corpus_fixture_root()
    except ImportSourceError as error:
        raise ClientFixtureError(str(error)) from error
    return FIXTURE_ROOT if corpus is None else corpus


def load_client_fixture(client: str, name: str) -> Any | None:
    """Return the parsed ``fixtures/<client>/<name>.yaml``, or ``None`` when there is none."""

    if not isinstance(client, str) or not _CLIENT_SLUG.match(client):
        raise ClientFixtureError(f"not a valid client slug: {client!r}")
    if not _NAME.match(name):
        raise ClientFixtureError(f"not a valid fixture name: {name!r}")
    path = fixture_root() / client / f"{name}.yaml"
    if not path.is_file():
        return None
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ClientFixtureError(f"{path.name} for client {client!r} is not valid YAML: {exc}") from exc


def load_typed_links(client: str) -> list[tuple[str, str, str]]:
    """The ``(source slug, target slug, predicate)`` edges the client's pages carry."""

    data = load_client_fixture(client, "typed_links")
    if data is None:
        return []
    edges: list[tuple[str, str, str]] = []
    for entry in data:
        if not (isinstance(entry, list) and len(entry) == 3 and all(isinstance(v, str) and v for v in entry)):
            raise ClientFixtureError(f"typed link must be three non-empty strings: {entry!r}")
        edges.append((entry[0], entry[1], entry[2]))
    return edges


def load_gap_pages(client: str, source_ref: str) -> list[dict[str, Any]]:
    """The client's known gap pages, each stamped with ``source_ref``."""

    data = load_client_fixture(client, "gap_pages")
    if data is None:
        return []
    pages: list[dict[str, Any]] = []
    for entry in data:
        if not isinstance(entry, dict):
            raise ClientFixtureError(f"gap page must be an object: {entry!r}")
        missing = {"slug", "title", "page_type", "body", "grounding"} - set(entry)
        if missing:
            raise ClientFixtureError(f"gap page {entry.get('slug')!r} is missing {sorted(missing)}")
        pages.append({**entry, "source_ref": source_ref})
    return pages
