"""What an import must be told about a source, never what it infers.

Provenance is a claim about the past: which bytes were read, who wrote them, when they were
authored, when they were brought into the import, and what relationship the source itself
states between the client and its subject. None of that is derivable from the file. A digest
says nothing about authoring, a filesystem timestamp is not a commit, and "direct competitor"
is the client's judgement about its own market -- so every field here arrives from the
operator, in the client's curation fixture, and a missing, blank or placeholder-shaped value
is refused rather than filled in.

The digest is still *checked* against the bytes. Supplying it is how an import states which
text it means: a file whose bytes hash to something else stops the import, instead of being
labelled with dates that describe text nobody read.

Determinism is the point of keeping this as data. The reader consults no clock, no mtime and
no git state; the same bytes plus the same metadata produce the same pages, and changing the
text requires changing the metadata, which is a person's act in a reviewed file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Mapping

#: A sha256 as the digest is written everywhere else in the bundle: lowercase hex, no prefix.
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
#: A full commit id. Abbreviations are refused: two commits share a prefix, and a citation
#: that resolves to more than one object is not a citation.
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
#: A calendar date. A timestamp here is refused, because ``as_of`` is derived from it and two
#: spellings of one day would give two pages.
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: Every field the metadata may carry, and the four it must.
FIELDS = frozenset(
    {
        "sha256",
        "authored_on",
        "authored_commit",
        "copied_on",
        "copied_commit",
        "relationship",
        "authored_in",
        "pricing_basis",
    }
)
REQUIRED = frozenset({"sha256", "authored_on", "copied_on", "relationship"})


class SourceProvenanceError(ValueError):
    """Supplied provenance is absent, incomplete, or shaped like a guess."""


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise SourceProvenanceError(f"provenance {field!r} is a string, not {value!r}")
    text = value.strip()
    if "\n" in text or "\r" in text:
        raise SourceProvenanceError(
            f"provenance {field!r} is one line; it is written into a page, so a second line "
            "would silently become page structure"
        )
    return text


def _digest(value: Any) -> str:
    text = _text(value, "sha256")
    if not _SHA256.fullmatch(text):
        raise SourceProvenanceError(
            f"provenance 'sha256' is 64 lowercase hex characters; {text!r} is not a digest"
        )
    return text


def _commit(value: Any, field: str) -> str:
    text = _text(value, field)
    if not text:
        return ""
    if not _COMMIT.fullmatch(text):
        raise SourceProvenanceError(
            f"provenance {field!r} is a full 40-character lowercase commit id or empty; "
            f"{text!r} is neither, and a name like HEAD or a shortened id is not a citation"
        )
    return text


def _day(value: Any, field: str) -> str:
    text = _text(value, field)
    if not _ISO_DATE.fullmatch(text):
        raise SourceProvenanceError(
            f"provenance {field!r} is a calendar date (YYYY-MM-DD); {text!r} is not one"
        )
    try:
        date.fromisoformat(text)
    except ValueError as error:
        raise SourceProvenanceError(
            f"provenance {field!r} is not a real date: {text!r}"
        ) from error
    return text


@dataclass(frozen=True)
class SourceProvenance:
    """One source's recorded identity, dates and stated relationship.

    ``authored_commit`` and ``copied_commit`` are optional because an operator's corpus is a
    directory, not necessarily a checkout: when there is no commit to name, the field is empty
    and no citation is invented. ``authored_in`` and ``pricing_basis`` are optional because
    they are claims about the material ("the v2 repository", "2024-era material") that only
    the operator can make; when absent, the sentence that would carry them is not written.
    """

    sha256: str
    authored_on: str
    copied_on: str
    relationship: str
    authored_commit: str = ""
    copied_commit: str = ""
    authored_in: str = ""
    pricing_basis: str = ""

    @classmethod
    def from_mapping(cls, value: Any) -> "SourceProvenance":
        """The fixture's ``provenance`` mapping, refused unless every field is explicit."""

        if not isinstance(value, Mapping):
            raise SourceProvenanceError(
                "provenance is a mapping of sha256, authored_on, copied_on and relationship "
                "at least; it is never omitted, because nothing about it can be inferred"
            )
        unknown = sorted(set(value) - FIELDS)
        missing = sorted(REQUIRED - set(value))
        if unknown or missing:
            raise SourceProvenanceError(
                f"provenance with unknown={unknown} missing={missing}"
            )
        provenance = cls(
            sha256=_digest(value["sha256"]),
            authored_on=_day(value["authored_on"], "authored_on"),
            copied_on=_day(value["copied_on"], "copied_on"),
            relationship=_text(value["relationship"], "relationship"),
            authored_commit=_commit(value.get("authored_commit", ""), "authored_commit"),
            copied_commit=_commit(value.get("copied_commit", ""), "copied_commit"),
            authored_in=_text(value.get("authored_in", ""), "authored_in"),
            pricing_basis=_text(value.get("pricing_basis", ""), "pricing_basis"),
        )
        if not provenance.relationship:
            raise SourceProvenanceError(
                "provenance 'relationship' is empty; the page states the relationship the "
                "client records, and this reader will not write one on the client's behalf"
            )
        if provenance.copied_on < provenance.authored_on:
            raise SourceProvenanceError(
                f"provenance says the source was copied on {provenance.copied_on}, before it "
                f"was authored on {provenance.authored_on}; one of the two dates is wrong"
            )
        return provenance

    def fields(self) -> dict[str, str]:
        """The recorded identity as page fields, in a fixed order, empty values omitted."""

        recorded = {
            "sha256": self.sha256,
            "authored_on": self.authored_on,
            "authored_commit": self.authored_commit,
            "copied_on": self.copied_on,
            "copied_commit": self.copied_commit,
        }
        return {key: value for key, value in recorded.items() if value}

    def verify_digest(self, digest: str, path: Any) -> None:
        """Refuse text whose bytes are not the text this provenance describes."""

        if digest != self.sha256:
            raise SourceProvenanceError(
                f"{path} hashes to {digest}, not the sha256 this import records "
                f"({self.sha256}); re-read the file, and if its new text is the text you "
                "mean, record the new digest and authored_on together in the client's "
                "import metadata before the bundle can claim what the file says"
            )
