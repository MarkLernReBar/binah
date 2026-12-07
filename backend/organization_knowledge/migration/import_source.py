"""Where an operator's import corpus lives, and how one recorded source path resolves.

A client's own documents are tenant data and are not shipped in this checkout. A fixture
therefore records a path *relative to a named root*, and the operator names the root at run
time with ``BINAH_IMPORT_CORPUS_ROOT``. Exactly two roots exist and the fixture says which one
it means:

``repository``
    The packaged tree (``/path/to/checkout``). Fixtures and synthetic sources live here.

``corpus``
    The operator's directory, which is never inside the checkout. Layout::

        $BINAH_IMPORT_CORPUS_ROOT/
            fixtures/<client>/<name>.yaml     # the client's metadata, including provenance
            <whatever path the fixture records>   # the client's documents

Resolution never searches and never falls back. A path missing from the root the fixture names
is refused with the root and the path in the message, so an import cannot quietly read a
different file than the one it recorded, and a run cannot appear to succeed by reading the
packaged tree when the operator meant the corpus.
"""

from __future__ import annotations

import os
from pathlib import Path

#: The environment variable that names the operator's corpus root. Unset means "no corpus";
#: it never means "look somewhere else".
CORPUS_ROOT_ENV = "BINAH_IMPORT_CORPUS_ROOT"

#: The subdirectory of the corpus that mirrors ``fixtures/``.
CORPUS_FIXTURES = "fixtures"

#: The closed set of roots a fixture may name.
SOURCE_ROOTS = ("repository", "corpus")


class ImportSourceError(ValueError):
    """A recorded source path does not resolve to exactly one readable file."""


def corpus_root() -> Path | None:
    """The operator's corpus root, or ``None`` when none is configured."""

    raw = os.environ.get(CORPUS_ROOT_ENV, "").strip()
    if not raw:
        return None
    root = Path(raw).expanduser()
    if not root.is_absolute():
        raise ImportSourceError(
            f"{CORPUS_ROOT_ENV} is an absolute path; {raw!r} is relative, so it would name a "
            "different directory depending on where the process started"
        )
    if not root.is_dir():
        raise ImportSourceError(
            f"{CORPUS_ROOT_ENV} names {root}, which is not a directory; the corpus is the "
            "operator's own tree and this module will not create or guess one"
        )
    return root


def corpus_fixture_root() -> Path | None:
    """The corpus's ``fixtures/`` directory, or ``None`` when no corpus is configured."""

    root = corpus_root()
    return None if root is None else root / CORPUS_FIXTURES


def _relative(recorded: str) -> Path:
    """A recorded path, refused unless it is plainly relative."""

    if not isinstance(recorded, str) or not recorded.strip():
        raise ImportSourceError("a recorded source path is a non-empty string")
    text = recorded.strip()
    if text.startswith("~"):
        raise ImportSourceError(
            f"the recorded source {text!r} starts with '~'; a home-relative path resolves to "
            "a different file per user, so it is not a recorded path"
        )
    if "\\" in text:
        raise ImportSourceError(
            f"the recorded source {text!r} carries a backslash; record it with '/' so one path "
            "means one file on every host"
        )
    path = Path(text)
    if path.is_absolute():
        raise ImportSourceError(
            f"the recorded source {text!r} is absolute; a source is recorded relative to the "
            "root the fixture names, so a bundle can say which root it came from"
        )
    if ".." in path.parts:
        raise ImportSourceError(
            f"the recorded source {text!r} walks up out of its root; a source stays inside the "
            "root the fixture names"
        )
    return path


def resolve_source(recorded: str, *, source_root: str, repository_root: Path) -> Path:
    """The one file a fixture's ``source`` names, inside the root that fixture names.

    ``source_root`` is a member of :data:`SOURCE_ROOTS`; the caller validates it, and an
    unknown one is refused here too so a direct caller cannot smuggle a search path in.
    """

    if source_root not in SOURCE_ROOTS:
        raise ImportSourceError(
            f"the source root {source_root!r} is not one of {list(SOURCE_ROOTS)}; a source is "
            "read from exactly one named root"
        )
    relative = _relative(recorded)
    if source_root == "repository":
        root = Path(repository_root)
        if not root.is_dir():
            raise ImportSourceError(f"the repository root {root} is not a directory")
    else:
        root = corpus_root()
        if root is None:
            raise ImportSourceError(
                f"the fixture records its source in the operator corpus, and "
                f"{CORPUS_ROOT_ENV} is unset; set it to the corpus directory "
                f"(the source is {recorded!r})"
            )
    candidate = (root / relative).resolve()
    root_resolved = root.resolve()
    if candidate != root_resolved and root_resolved not in candidate.parents:
        raise ImportSourceError(
            f"the recorded source {recorded!r} resolves to {candidate}, outside {root_resolved}"
        )
    if not candidate.is_file():
        raise ImportSourceError(
            f"the recorded source {recorded!r} is not a file under {root_resolved}"
        )
    return candidate
