"""Read a client's v2 battle-card markdown as Brain pages.

The client is data, not code: this module names no client and none of its rivals. The file's
path, the name the pages speak in and the file's own vocabulary (its rival sections, objection
addresses and label words, :class:`BattleCardRules`) all arrive from the client's curation
fixture, which is also where the recorded reader is named. Its provenance -- the sha256 the
import expects, the authoring and copy dates, the commits when there are any, and the
relationship sentence each competitor page states -- arrives from the same fixture as
:class:`~organization_knowledge.migration.source_provenance.SourceProvenance`. Nothing about
provenance is derived here: a digest describes bytes and says nothing about who wrote them, an
mtime is not a commit, and the relationship between a client and its rivals is the client's
own statement.

**Boundary.** This is a leaf reader: it imports no Django model and no other migration module,
so it cannot take part in an import cycle. It is not a second extractor home —
:mod:`organization_knowledge.migration.legacy_source_readers` keeps the v2 YAML and prompt
extractors — and the client fixture selects it by name from
:data:`organization_knowledge.migration.bundle_curation.SOURCE_READERS`, the way
:mod:`organization_knowledge.migration.runner` selects a reader by source kind. A fixture names a
member of a closed set; it never names a callable.

The file is the only place a client's own competitive knowledge exists. It is written by that
client's team, so every page this reader produces is ``human-stated`` and cites the file, its
sha256, the dates it was authored and copied, and the commits when the operator records any.

Two stores read that one file and neither is the other's copy: ``import_battle_cards``
(through the client's ``configure_*_brain`` bootstrap) writes the ``BattleCard`` rows the
content generator reads, and this reader writes the Brain pages a person reviews. The digest
is recorded on every page and checked against the bytes on every read, so text that changed
without its metadata changing is refused instead of being cited under the old dates.

The reader is deterministic: it reads the file's bytes, never its mtime or its git history,
and the dates come from the supplied metadata. The same bytes and the same metadata give the
same pages; different text needs different metadata, which is a person's edit in a reviewed
file.

Source structure, as measured on the tracked file: each competitor is one ``# Name`` section
(``^# (\\w+)$``), and the sections are not parallel — two carry a second "Knowledge Hub" /
"Feature showdown" half, the other two carry five blocks each. So blocks are found by their
own label rather than by position, and a label this module does not recognise contributes
nothing: it is never guessed at, and adding it to :func:`_role` or to the client's
``label_words`` is a person's decision, made where the reader's tests can see the result.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from .source_provenance import SourceProvenance

#: Competitor, battle-card and objection pages are re-read inside a quarter.
REVIEW_TTL_DAYS = 90

#: The client's team wrote the file. Nothing in it is a model's inference.
CONFIDENCE = "human-stated"

#: What no page may say, whatever the file says above it. This is the guardrail the pages
#: carry so a reader does not have to find it elsewhere.
def _never_say(client: str) -> str:
    """The guardrail the competitor pages carry, so a reader need not find it elsewhere."""

    return f"""**What never to say**
- No disparagement beyond the claims on this page: no accusation, no motive, no "they don't care".
- No number the file does not carry. No market share, no customer count, no growth figure.
- No competitor price, ever, in a message: the prices the file records are dated (see below)
  and quoting a competitor's price is a claim {client} cannot stand behind.
- Never state or imply {client}'s own price. The Brain holds no approved price to quote."""

_PRICING_HEADING = "**Pricing intel (dated, not current; verify before use)**"

#: The pain block of each competitor becomes one objection page, and each one-liner the file
#: lists under "Objection Handles" another. Both are keyed by the opening words of the line in
#: the client's :class:`BattleCardRules`: a slug is a stable address, so a source edit inside
#: the sentence must not silently rename or drop the page, and a prefix the rules do not carry
#: is refused. The title is a person's short name for the objection, not a truncation.


class BattleCardReaderError(ValueError):
    """The source file is not in the shape the recorded rules expect."""


@dataclass(frozen=True)
class BattleCardRules:
    """One client's battle-card vocabulary: data from its curation fixture, never code.

    ``competitors`` maps each ``# Name`` section the file carries to the page the bundle
    already holds for that rival, so the reader replaces its body instead of adding a second
    page about the same company; a section outside it is refused. ``objections`` is
    ``(competitor, opening words, slug, title)`` per pain line and ``handles`` is
    ``(opening words, slug, title)`` per one-liner. ``label_words`` are the extra words a
    bare label line in this file opens with (its product tiers, say), and ``gap_labels`` the
    words of a block that lists what a rival has and the client does not.
    """

    competitors: Mapping[str, str]
    objections: tuple[tuple[str, str, str, str], ...]
    handles: tuple[tuple[str, str, str], ...]
    label_words: tuple[str, ...] = ()
    gap_labels: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, value: Any) -> "BattleCardRules":
        """The fixture's ``rules`` mapping, refused unless every row has its exact shape."""

        if not isinstance(value, Mapping):
            raise BattleCardReaderError("battle-card rules are a mapping")
        fields = {"competitors", "objections", "handles", "label_words", "gap_labels"}
        unknown = sorted(set(value) - fields)
        missing = sorted({"competitors", "objections", "handles"} - set(value))
        if unknown or missing:
            raise BattleCardReaderError(
                f"battle-card rules with unknown={unknown} missing={missing}"
            )
        competitors = value["competitors"]
        if not isinstance(competitors, Mapping) or not competitors:
            raise BattleCardReaderError("battle-card rules name no competitor section")

        def rows(name: str, width: int) -> tuple[tuple[str, ...], ...]:
            raw = value.get(name) or ()
            if not isinstance(raw, Sequence) or isinstance(raw, str):
                raise BattleCardReaderError(f"battle-card rules {name!r} is a list")
            parsed = []
            for row in raw:
                if (
                    isinstance(row, str)
                    or not isinstance(row, Sequence)
                    or len(row) != width
                    or not all(isinstance(cell, str) and cell.strip() for cell in row)
                ):
                    raise BattleCardReaderError(
                        f"battle-card rules {name!r} row {row!r} is not {width} words"
                    )
                parsed.append(tuple(row))
            return tuple(parsed)

        def words(name: str) -> tuple[str, ...]:
            raw = value.get(name) or ()
            if (
                isinstance(raw, str)
                or not isinstance(raw, Sequence)
                or not all(isinstance(word, str) and word.strip() for word in raw)
            ):
                raise BattleCardReaderError(f"battle-card rules {name!r} is a list of words")
            return tuple(raw)

        rules = cls(
            competitors={str(name): str(slug) for name, slug in competitors.items()},
            objections=rows("objections", 4),  # type: ignore[arg-type]
            handles=rows("handles", 3),  # type: ignore[arg-type]
            label_words=words("label_words"),
            gap_labels=words("gap_labels"),
        )
        strays = sorted({row[0] for row in rules.objections} - set(rules.competitors))
        if strays:
            raise BattleCardReaderError(
                f"battle-card objection rows name {strays}, which no competitor section is"
            )
        return rules


#: A public customer story the file names: a line that ends in a URL, which is how the file
#: records one. A bullet is not one — the file's own links live inside bullets — and the line
#: has to carry a ``label: url`` shape, so a marketing link is not mistaken for a customer.
_STORY_LINE = re.compile(r"^(?P<label>.+):\s*(?P<url>https?://\S+)$")
#: The channel a story was published on, dropped from the name the page uses.
_STORY_CHANNELS = ("LinkedIn Post", "LinkedIn", "Substack Post", "Substack", "Post")
#: The reasons a named customer gives, as the file lists them.
_WHY_SWITCHED = re.compile(r"^Why\s+(?P<name>[A-Za-z][^:\n]*?)\s+Switched\b.*:\s*$", re.MULTILINE)

_NEVER_SAY_TAIL = """**What never to say**
- No disparagement beyond the claims on this page.
- No number and no price the file does not carry."""

SECTION_PATTERN = re.compile(r"^# (\w+)\s*$", re.MULTILINE)
_HEADING = re.compile(r"^(#{1,4})\s*(.+?)\s*$")
#: A label the file writes as a bare line rather than as a heading. One half of the file in
#: particular writes its feature lists that way ("Features <client> has  that are not
#: included on <product>"), so a block start is recognised by the word it opens with: these
#: generic words, and the client's own ``label_words``.
_BARE_LABELS = ("market reputation", "positioning and messaging")
_LABEL_WORDS = (
    "features?",
    "top",
    "exclusive",
    "shared",
    "market reputation",
    "positioning and messaging",
    "competitor profile",
    "pricing",
)


def _label_line(rules: BattleCardRules) -> re.Pattern[str]:
    words = (*_LABEL_WORDS, *(re.escape(word) for word in rules.label_words))
    return re.compile(r"^(?:" + "|".join(words) + r")\b|\bpricing intel\b", re.IGNORECASE)


#: A label the file numbers like a list item ("4. <Rival> Pricing Intel") instead of heading.
_NUMBERED_LABEL = re.compile(r"^\d+[.)]\s+(?P<text>.+)$")

#: Unicode punctuation the file uses, folded to ASCII so one label reads one way.
_FOLDED = str.maketrans(
    {"\u2011": "-", "\u2013": "-", "\u2014": "-", "\u2018": "'", "\u2019": "'",
     "\u201c": '"', "\u201d": '"', "\u00a0": " "}
)

_BULLET = re.compile(r"^\s*[*-]\s+(?P<text>.+?)\s*$")
_NUMBERED = re.compile(r"^\s*\d+\.\s+(?P<text>.+?)\s*$")
_FOLLOW_UP = re.compile(r"^[\s*-]*(?:follow[- ]?up question\s*:?\s*)?(?P<text>.+?)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class BattleCardPages:
    """What one file says, as page records and link rows.

    One record shape for every page: the reader does not know which slugs the bundle already
    carries, so it does not decide what is a replacement and what is an addition. The
    curation owns that decision (a slug the bundle carries keeps its type and title and takes
    the new body and provenance; a slug it does not carry is added), which is also why a
    reader page for a competitor's battle card can exist before that page does.
    """

    source: Mapping[str, str]
    pages: tuple[Mapping[str, Any], ...]
    links: tuple[Mapping[str, Any], ...]
    extend: tuple[Mapping[str, Any], ...]

    def slugs(self) -> tuple[str, ...]:
        return tuple(sorted(page["slug"] for page in self.pages))


def backend_root() -> Path:
    """The application root — ``backend/`` — from this module's own location.

    Not the repository root: a published image carries ``backend/`` and nothing above it, so a
    runtime module that anchors higher breaks on the image while passing in a checkout. The one
    recorded path below is written in the repository-relative form a page uses, computed from
    this root rather than by walking up to it.
    """

    return Path(__file__).resolve().parents[2]


def _recorded_path(path: Path) -> str:
    """The path a page records: ``backend/…`` when the file is inside the application."""

    resolved = path.resolve()
    try:
        return f"backend/{resolved.relative_to(backend_root().resolve()).as_posix()}"
    except ValueError:
        return str(path)


def source_path(source: str | Path) -> Path:
    path = Path(source)
    if not path.is_file():
        raise BattleCardReaderError(f"battle-card source not found: {path}")
    return path


def source_digest(source: str | Path) -> str:
    """The sha256 of the source bytes, the same figure every page records."""

    return hashlib.sha256(source_path(source).read_bytes()).hexdigest()


def read(
    source: str | Path,
    *,
    client: str,
    rules: Mapping[str, Any],
    provenance: SourceProvenance | Mapping[str, Any],
    recorded_path: str | None = None,
) -> BattleCardPages:
    """Parse one battle-card markdown into the pages the bundle carries.

    Deterministic: the same bytes and the same supplied metadata give the same records in the
    same order, and no clock, filesystem timestamp or git state is consulted. ``rules`` is the
    client's recorded vocabulary for the file (:class:`BattleCardRules`); ``provenance`` is
    the digest, dates, commits and relationship the operator records beside it. Neither is
    defaulted: an import that cannot say which text it read, when it was written and how the
    client describes the relationship does not produce pages.

    ``recorded_path`` is the path the pages cite, which is the fixture's own recorded source
    string. It is passed in rather than derived so a file read from the operator's corpus
    (outside this checkout) is still cited by the relative path the fixture names, and the
    caller can refuse a reader that cites a different file than the one it recorded.
    """

    if not str(client or "").strip():
        raise BattleCardReaderError("the reader needs the name its pages speak in")
    vocabulary = (
        rules if isinstance(rules, BattleCardRules) else BattleCardRules.from_mapping(rules)
    )
    recorded = (
        provenance
        if isinstance(provenance, SourceProvenance)
        else SourceProvenance.from_mapping(provenance)
    )
    path = source_path(source)
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    recorded.verify_digest(digest, path)
    text = raw.decode("utf-8").translate(_FOLDED)

    sections = _competitor_sections(text, vocabulary)
    cited = _cited_path(path, recorded_path)
    source = {"path": cited, **recorded.fields()}
    source_ref = {"kind": "v2_source", "link_type": "evidenced_by", **source}
    as_of = f"{recorded.authored_on}T00:00:00+00:00"

    pages: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    differentiators: list[tuple[str, str]] = []

    for name in sorted(sections):
        slug = vocabulary.competitors[name]
        blocks = _blocks(sections[name], vocabulary)
        competitor_body, positioning_block = _competitor_body(
            name, blocks, client, vocabulary, recorded
        )
        differentiators.append((name, positioning_block))
        pages.append(
            _page(
                slug=slug,
                page_type="competitor",
                title=name,
                body=competitor_body,
                as_of=as_of,
                source_refs=[dict(source_ref)],
                reason=f"the file's {name} section is the client's own competitive knowledge",
            )
        )

        battle_card_slug = f"battle-card-{slug}"
        pages.append(
            _page(
                slug=battle_card_slug,
                page_type="battle-card",
                title=f"Battle Card: {name}",
                body=_battle_card_body(name, blocks, client, vocabulary),
                as_of=as_of,
                source_refs=[dict(source_ref)],
                reason=(
                    f"the file's {name} section read as a battle card: how we win, the traps, "
                    "the talk tracks and the feature comparison"
                ),
            )
        )
        links.append(
            {
                "source": battle_card_slug,
                "target": slug,
                "anchor": "battle_card_for",
                "predicate": None,
            }
        )

        pages.extend(_objection_pages(name, blocks, source_ref, as_of, client, vocabulary))

    for name, slug_name in ((name, slug) for name in sorted(sections) for slug in [vocabulary.competitors[name]]):
        pages.extend(
            _customer_story_pages(sections[name], name, slug_name, source_ref, as_of)
        )
    pages.sort(key=lambda page: page["slug"])

    return BattleCardPages(
        source=source,
        pages=tuple(pages),
        links=tuple(sorted(links, key=lambda link: (link["source"], link["target"], link["anchor"]))),
        extend=(
            {
                "slug": "positioning",
                "section": _differentiators_section(differentiators, recorded),
                "source_refs": [dict(source_ref)],
            },
        ),
    )


def _cited_path(path: Path, recorded_path: str | None) -> str:
    """The path the pages cite: the fixture's recorded source, or this checkout's form.

    A page cites a path inside the root the fixture names, never a host path: an operator's
    corpus lives outside this checkout, and an absolute path written into a page would publish
    where that operator keeps its client's data. So an absolute, home-relative, escaping or
    backslash path is refused here rather than recorded.
    """

    cited = _recorded_path(path) if recorded_path is None else str(recorded_path).strip()
    if not cited:
        raise BattleCardReaderError(
            "the caller recorded an empty source path; a page must be able to say which file "
            "it came from"
        )
    if (
        cited.startswith(("/", "~"))
        or "\\" in cited
        or ".." in Path(cited).parts
        or "\x00" in cited
    ):
        raise BattleCardReaderError(
            f"the path a page would cite ({cited!r}) is not relative to the root the fixture "
            "names; a page records the source's recorded path, never a host path"
        )
    return cited


# ---------------------------------------------------------------------------
# sections and blocks
# ---------------------------------------------------------------------------


def _competitor_sections(text: str, rules: BattleCardRules) -> dict[str, str]:
    """The ``# Name`` sections this reader writes pages for, refusing an unknown one.

    The allowlist is the client's recorded competitors, the same names ``import_battle_cards``
    imports: a fifth section a person adds to the file is a decision about which rivals the
    client tracks, and the reader says so instead of inventing a page for it.
    """

    parts = SECTION_PATTERN.split(text)
    sections: dict[str, str] = {}
    for index in range(1, len(parts), 2):
        name = parts[index].strip()
        if name not in rules.competitors:
            raise BattleCardReaderError(
                f"the battle-card file has a section for {name!r}, which this reader has no "
                "page for; record the rival in the client's battle-card rules first"
            )
        sections[name] = parts[index + 1] if index + 1 < len(parts) else ""
    missing = sorted(set(rules.competitors) - set(sections))
    if missing:
        raise BattleCardReaderError(
            f"the battle-card file no longer carries a section for {missing}; every direct "
            "rival needs a competitor page"
        )
    return sections


def _blocks(section: str, rules: BattleCardRules) -> list[tuple[str, str]]:
    """``(label, text)`` for each labelled block of one competitor section, in file order."""

    blocks: list[tuple[str, list[str]]] = []
    label_line = _label_line(rules)
    for line in section.splitlines():
        heading = _HEADING.match(line)
        if heading:
            blocks.append((heading.group(2), []))
            continue
        if _is_label(line, label_line):
            blocks.append((line.strip().strip("*").strip(), []))
            continue
        if blocks:
            blocks[-1][1].append(line)
    return [(label, _clean("\n".join(lines))) for label, lines in blocks]


def _is_label(line: str, label_line: re.Pattern[str]) -> bool:
    """A short line the file uses as a heading without the ``#`` that would make it one."""

    text = line.strip()
    if not text or text[0] in "*-#" or len(text) > 140:
        return False
    numbered = _NUMBERED_LABEL.match(text)
    if numbered:
        text = numbered.group("text").strip()
    elif text[0].isdigit():
        return False
    return bool(label_line.search(text))


def _normalise(label: str) -> str:
    text = label.replace("*", "").replace("#", "").translate(_FOLDED).lower()
    text = text.replace("&", "and")
    return re.sub(r"\s+", " ", text).strip(" .:?\'\"")


def _clean(text: str) -> str:
    """The file's markdown escapes removed, whitespace normalised, nothing reworded."""

    text = re.sub(r"\\([^\w\s])", r"\1", text)
    lines = [
        line.rstrip()
        for line in text.splitlines()
        if not re.fullmatch(r"\s*(?:-{3,}|\\?-{10,})\s*", line)
    ]
    body = "\n".join(lines).strip()
    body = re.sub(r"\n{3,}", "\n\n", body)
    return body


def _role(label: str, client: str, rules: BattleCardRules) -> str | None:
    """What one labelled block is, or ``None`` when the reader has no page for it."""

    text = _normalise(label)
    if "competitor profile" in text:
        return "profile"
    if text == "market reputation":
        return "reputation"
    if text == "positioning and messaging":
        return "positioning"
    if "pricing" in text or (text.startswith("how ") and text.endswith("priced")):
        return "pricing"
    if text == "talk tracks and trap questions":
        return "trap"
    if text.startswith("objection handles"):
        return "handles"
    if text == "competitive framing":
        return "framing"
    alias = _normalise(client)
    if (
        "exclusive" in text
        or f"{alias} has that" in text
        or f"{alias} only" in text
    ):
        return "advantages"
    if "shared features" in text or "have in common" in text:
        return "shared"
    if any(word in text for word in rules.gap_labels) or "features they have that we don" in text:
        return "gaps"
    if f"has that {alias} does not" in text or f"not offered on {alias}" in text:
        return "gaps"
    if text.startswith("what makes you different"):
        return "pain"
    return None


def _by_role(
    blocks: Sequence[tuple[str, str]], role: str, client: str, rules: BattleCardRules
) -> list[str]:
    return [text for label, text in blocks if _role(label, client, rules) == role and text.strip()]


def _unique(bullets: Sequence[str]) -> list[str]:
    """The same bullet written twice in the file — the two halves repeat — appears once."""

    seen: set[str] = set()
    kept: list[str] = []
    for bullet in bullets:
        key = _normalise(bullet)
        if key in seen:
            continue
        seen.add(key)
        kept.append(bullet)
    return kept


def _role_bullets(
    blocks: Sequence[tuple[str, str]], role: str, client: str, rules: BattleCardRules
) -> list[str]:
    """Every bullet the blocks for one role carry, deduplicated, in file order."""

    return _unique(
        [point for text in _by_role(blocks, role, client, rules) for point in _bullets(text)]
    )


def _first(
    blocks: Sequence[tuple[str, str]], role: str, client: str, rules: BattleCardRules
) -> str:
    found = _by_role(blocks, role, client, rules)
    return found[0] if found else ""


# ---------------------------------------------------------------------------
# competitor page
# ---------------------------------------------------------------------------


def _competitor_body(
    name: str,
    blocks: Sequence[tuple[str, str]],
    client: str,
    rules: BattleCardRules,
    provenance: SourceProvenance,
) -> tuple[str, str]:
    """The competitor page: profile, reputation, relationship, how to talk about it, pricing.

    Every paragraph is the file's own text under the heading that names what it is. The two
    sentences the page adds are its relationship statement -- the relationship the client
    records in its import metadata, because whether a rival is direct is the client's
    judgement and not this reader's -- and the never-say list, which is the page's own rule
    rather than a claim about the competitor.
    """

    profile = _first(blocks, "profile", client, rules)
    reputation = _first(blocks, "reputation", client, rules)
    positioning = _first(blocks, "positioning", client, rules)
    pricing = _first(blocks, "pricing", client, rules)
    if not profile:
        raise BattleCardReaderError(f"the {name} section has no competitor profile block")
    if not positioning:
        raise BattleCardReaderError(f"the {name} section has no positioning block")

    if not _bullets(positioning):
        raise BattleCardReaderError(f"the {name} positioning block carries no bullet points")

    parts = ["**Profile**", profile, "**Market reputation**", reputation or "_None recorded._"]
    parts.append(f"**Relationship:** {provenance.relationship}")
    parts.append(f"**How {client} may talk about it**")
    parts.append(
        "**What to say** - how to talk about this rival, in the file's own words, verbatim"
    )
    parts.append(positioning)
    parts.append(_never_say(client))
    if pricing:
        parts.append(_PRICING_HEADING)
        parts.append(_pricing_note(provenance))
        parts.append(pricing)
    body = "\n\n".join(part for part in parts if part.strip())
    _refuse_price_outside_the_dated_section(name, body, client)
    return body, positioning


def _pricing_note(provenance: SourceProvenance) -> str:
    """The dated heading's note: the recorded dates, and the material's recorded basis.

    Every claim here is supplied. The authoring repository and the material's era are the
    operator's to state -- neither is visible in the file -- so a missing value removes its
    clause instead of filling it with a plausible one.
    """

    origin = f"authored in {provenance.authored_in}; " if provenance.authored_in else ""
    basis = f", on {provenance.pricing_basis}" if provenance.pricing_basis else ""
    return (
        f"Source date: {provenance.authored_on} ({origin}copied into the import on "
        f"{provenance.copied_on}){basis}. These figures are recorded, not current: a "
        "competitor changes its price without telling anyone, and nothing here has been "
        "re-read since. Verify before use, and never quote a competitor price in a message."
    )


# ---------------------------------------------------------------------------
# battle card
# ---------------------------------------------------------------------------


def _refuse_price_outside_the_dated_section(name: str, body: str, client: str) -> None:
    """The copy a rep may quote carries no competitor price; only the dated section does.

    Structural: the guard reads the "How <client> may talk about it" region, not the whole
    page (the profile records the source's own history, an acquisition valuation) and not a
    bare ``$`` (a positioning bullet that says "cheaper per unit" is a comparison). A unit or
    tier price, a monthly minimum or an ACH fee in the talk-about copy is refused, because
    that is the sentence a message would repeat as current.
    """

    heading = f"**How {client} may talk about it**"
    if heading not in body:
        return
    talk = body.partition(heading)[2].partition(_PRICING_HEADING)[0]
    match = re.search(r"\$\s?\d|/\s?unit|/\s?mo\b|ACH \$", talk, re.IGNORECASE)
    if match:
        raise BattleCardReaderError(
            f"the {name} page states a competitor price ({match.group(0)!r}) in the copy a "
            "rep may quote; a price belongs only in the dated section"
        )


def _battle_card_body(
    name: str, blocks: Sequence[tuple[str, str]], client: str, rules: BattleCardRules
) -> str:
    """How we win, the landmines and trap questions, the talk tracks, the feature comparison.

    A competitor the file carries no trap questions or feature lists for says so: the section
    is absent rather than invented.
    """

    parts = [f"**Competitor:** {name}"]

    advantages = _role_bullets(blocks, "advantages", client, rules)
    shared = _role_bullets(blocks, "shared", client, rules)
    gaps = _role_bullets(blocks, "gaps", client, rules)
    framing = _first(blocks, "framing", client, rules)
    traps = _first(blocks, "trap", client, rules)
    pains = _pain_blocks(_first(blocks, "pain", client, rules))

    parts.append("**How we win**")
    if advantages:
        parts.append("\n".join(f"- {point}" for point in advantages))
    else:
        parts.append(
            f"The file records no feature {client} has that this competitor does not. What it "
            "records is the positioning below, and that is what the conversation carries.\n\n"
            + _first(blocks, "positioning", client, rules)
        )

    if framing:
        parts.append("**Competitive framing**")
        parts.append(framing)

    parts.append("**Landmines and trap questions**")
    if traps:
        parts.append(traps)
    else:
        parts.append(f"The file records no trap questions for {name}.")

    parts.append("**Talk tracks**")
    if pains:
        for pain in pains:
            track = [f"**When they say:** {pain['pain']}", f"> {pain['response']}"]
            if pain["follow_ups"]:
                track.append(
                    "**Ask next:**\n" + "\n".join(f"- {q}" for q in pain["follow_ups"])
                )
            parts.append("\n\n".join(track))
    else:
        parts.append(f"The file records no talk track for {name}.")

    parts.append("**Feature comparison**")
    if shared or gaps:
        if shared:
            parts.append(f"_{client} holds the edge:_")
            parts.append("\n".join(f"- {point}" for point in shared))
        if gaps:
            parts.append(f"_{name} has, and {client} does not:_")
            parts.append("\n".join(f"- {point}" for point in gaps))
    else:
        parts.append(
            f"The file's comparison for {name} is the positioning above; it lists no shared "
            f"features and no feature the competitor has that {client} does not."
        )

    parts.append(_NEVER_SAY_TAIL)
    return "\n\n".join(part for part in parts if part.strip())


# ---------------------------------------------------------------------------
# objections
# ---------------------------------------------------------------------------


def _objection_pages(
    name: str,
    blocks: Sequence[tuple[str, str]],
    source_ref: Mapping[str, str],
    as_of: str,
    client: str,
    rules: BattleCardRules,
) -> list[dict[str, Any]]:
    """One objection page per pain block, and one per recorded one-liner handle."""

    pages: list[dict[str, Any]] = []
    for pain in _pain_blocks(_first(blocks, "pain", client, rules)):
        slug, title = _matched_slug(name, pain["pain"], rules.objections)
        pages.append(
            _objection_page(
                slug=slug,
                title=title,
                objection=pain["pain"],
                answer=pain["response"],
                ask=pain["follow_ups"],
                competitor=name,
                source_ref=source_ref,
                as_of=as_of,
            )
        )

    for handle in _handle_blocks(_first(blocks, "handles", client, rules)):
        slug, title = _matched_slug(name, handle, rules.handles)
        objection, answer = _split_handle(handle)
        pages.append(
            _objection_page(
                slug=slug,
                title=title,
                objection=objection,
                answer=answer,
                ask=(),
                competitor=name,
                source_ref=source_ref,
                as_of=as_of,
            )
        )
    return pages


def _objection_page(
    *,
    slug: str,
    title: str,
    objection: str,
    answer: str,
    ask: Sequence[str],
    competitor: str,
    source_ref: Mapping[str, str],
    as_of: str,
) -> dict[str, Any]:
    body = [
        f"**Objection:** {objection}",
        f"**Best answer:** {answer}",
        "**Proof:** none recorded. The file states this answer and carries no customer result "
        "for it, and the Brain holds no approved proof point, so a draft that needs proof asks "
        "for a short conversation instead.",
        f"**About:** {competitor}.",
    ]
    if ask:
        body.append("**Ask next:**\n" + "\n".join(f"- {question}" for question in ask))
    return _page(
        slug=slug,
        page_type="objection",
        title=title,
        body="\n\n".join(body),
        as_of=as_of,
        source_refs=[dict(source_ref)],
        reason=(
            f"the file records this objection and its answer verbatim, and the Brain carried "
            f"no objection page for {competitor} besides the three gap-filler ones"
        ),
    )


def _matched_slug(
    name: str, text: str, table: Sequence[Sequence[str]]
) -> tuple[str, str]:
    normalized = _normalise(text)
    for entry in table:
        if len(entry) == 4:
            competitor, prefix, slug, title = entry
            if competitor == name and normalized.startswith(prefix):
                return slug, title
        else:
            prefix, slug, title = entry
            if normalized.startswith(prefix):
                return slug, title
    raise BattleCardReaderError(
        f"the file records the objection {text[:60]!r} for {name}, which no recorded slug "
        "covers; add it to the client's battle-card rules so the page keeps its address"
    )


def _answer(rest: str) -> str:
    text = rest.strip().lstrip("\u2018\u2019\'\"").strip()
    return text[:1].upper() + text[1:] if text else ""


def _split_handle(handle: str) -> tuple[str, str]:
    text = handle.strip().strip("\"\u2018\u2019'").strip()
    if "?" in text:
        question, _, rest = text.partition("?")
        return f"{question.strip()}?", _answer(rest) or text
    if "." in text:
        objection, _, rest = text.partition(".")
        return f"{objection.strip()}.", _answer(rest) or text
    return text, text


# ---------------------------------------------------------------------------
# customer proof the file names and cannot vouch for
# ---------------------------------------------------------------------------


def _customer_story_pages(
    section: str,
    competitor: str,
    competitor_slug: str,
    source_ref: Mapping[str, str],
    as_of: str,
) -> list[dict[str, Any]]:
    """The public customer stories the file names, as proposed proof points.

    Permission is the point. The file records a URL and, for one of them, the reasons the
    customer gives; it records nothing about whether the story may be cited, and no person has
    approved it, so the page says UNKNOWN and forbids a draft from quoting it.
    """

    reasons = _why_switched(section)
    pages: list[dict[str, Any]] = []
    for label, url in _story_lines(section):
        name = _story_name(label)
        slug = f"customer-proof-{competitor_slug}-{_slugify(name)}"
        detail = ""
        for customer, items in reasons.items():
            if customer and customer.lower() in name.lower():
                detail = (
                    f"The file records the reasons {name} gives for switching:\n\n"
                    + "\n".join(f"- {item}" for item in items)
                )
                break
        if not detail:
            detail = "The file names the story and records no detail from it."
        body = (
            f"**Source:** {url}\n\n"
            f"{detail}\n\n"
            "**Citation permission:** UNKNOWN. The client has not confirmed that this story may "
            "be cited, and no person has approved it. Do not quote it, name the customer, or "
            "summarise its claims in a message until permission is recorded here by a person."
        )
        pages.append(
            _page(
                slug=slug,
                page_type="customer-proof",
                title=f"Customer Proof: {name}",
                body=body,
                as_of=as_of,
                source_refs=[
                    {
                        "kind": "public_post",
                        "link_type": "evidenced_by",
                        "path": url,
                        "permission": "unknown",
                    },
                    dict(source_ref),
                ],
                reason=(
                    f"the file names this public customer story in the {competitor} section, "
                    "and the Brain holds no approved proof point; it lands proposed and says "
                    "permission is unknown"
                ),
            )
        )
    return pages


def _story_lines(section: str) -> list[tuple[str, str]]:
    """``(label, url)`` for each line of the section that records a story."""

    stories: list[tuple[str, str]] = []
    for line in section.splitlines():
        stripped = line.strip()
        if not stripped or stripped[0] in "*#-" or "http" not in stripped:
            continue
        match = _STORY_LINE.match(stripped)
        if match:
            stories.append((match.group("label").strip(), match.group("url").strip()))
    return stories


def _story_name(label: str) -> str:
    """The name a story is filed under: the last clause of the label, without its channel."""

    name = label.rsplit(":", 1)[-1].strip()
    for channel in _STORY_CHANNELS:
        if name.lower().endswith(channel.lower()):
            name = name[: -len(channel)].strip()
    return name


def _why_switched(section: str) -> dict[str, list[str]]:
    """The reasons a named customer gives, keyed by the first name in the heading."""

    reasons: dict[str, list[str]] = {}
    for match in _WHY_SWITCHED.finditer(section):
        name = match.group("name").strip().split()[0]
        items: list[str] = []
        for line in section[match.end():].splitlines():
            stripped = line.strip()
            if not stripped:
                if items:
                    break
                continue
            numbered = _NUMBERED.match(line)
            if numbered:
                items.append(_clean(numbered.group("text")))
                continue
            break
        if items:
            reasons[name] = items
    return reasons


def _slugify(text: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return text[:60].strip("-")


# ---------------------------------------------------------------------------
# positioning: a section the page gains, never a rewrite of its paragraph
# ---------------------------------------------------------------------------


def _differentiators_section(
    differentiators: Sequence[tuple[str, str]], provenance: SourceProvenance
) -> str:
    """One sentence, not a copy: the rival's own page carries the file's words.

    ``positioning`` is a Tier 0 page, so every character here is paid on every agent run, and
    the differentiators themselves live on the competitor page that quotes the file verbatim.
    The section names the rivals so a reader knows where to go; it does not restate them.
    """

    names = ", ".join(name for name, _block in differentiators)
    return (
        "**Differentiators by competitor** - the battle-card file's own positioning for "
        f"each recorded rival ({names}) is quoted verbatim on that rival's page "
        f"(source authored {provenance.authored_on})."
    )


# ---------------------------------------------------------------------------
# shared shapes
# ---------------------------------------------------------------------------


def _page(
    *,
    slug: str,
    page_type: str,
    title: str,
    body: str,
    as_of: str,
    source_refs: Sequence[Mapping[str, Any]],
    reason: str,
) -> dict[str, Any]:
    """One page record. The source decides the text, the type and the provenance.

    ``as_of`` is the source's own recorded authoring date, not the day the curation ran: the
    text is what the file said on that date, and a page asserting a second date beside the
    dated pricing note would be two answers to one question.

    ``last_verified`` is null on every page. The spec means "when a human or a trusted source
    last confirmed it", and a page counts fresh only after a person accepts it; stamping the
    source's date here would make an unreviewed page pass a freshness check nobody performed.
    """

    return {
        "slug": slug,
        "page_type": page_type,
        "title": title,
        "body": body,
        "as_of": as_of,
        "review_ttl": REVIEW_TTL_DAYS,
        "confidence": CONFIDENCE,
        "last_verified": None,
        "source_refs": [dict(reference) for reference in source_refs],
        "reason": reason,
    }


def _bullets(text: str) -> list[str]:
    points = []
    for line in text.splitlines():
        match = _BULLET.match(line) or _NUMBERED.match(line)
        if match:
            point = _clean(match.group("text"))
            if point:
                points.append(point)
    return points


def _handle_blocks(text: str) -> list[str]:
    return [
        _clean(match.group("text"))
        for line in text.splitlines()
        if (match := _BULLET.match(line))
    ]


def _pain_blocks(text: str) -> list[dict[str, Any]]:
    """The ``Pain:`` line, its quoted response and its follow-up questions, as written."""

    blocks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    quoted: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.lower().startswith("pain:"):
            if current is not None:
                current["response"] = _quote(quoted)
                blocks.append(current)
            current = {"pain": line.split(":", 1)[1].strip(), "response": "", "follow_ups": []}
            quoted = []
            continue
        if current is None:
            continue
        if "follow" in line.lower() and "question" in line.lower():
            question = _FOLLOW_UP.match(line)
            if question:
                current["follow_ups"].append(_quote([question.group("text")]))
            continue
        if _BULLET.match(line) or _NUMBERED.match(line):
            continue
        quoted.append(line)
    if current is not None:
        current["response"] = _quote(quoted)
        blocks.append(current)
    for block in blocks:
        if not block["response"]:
            raise BattleCardReaderError(
                f"the pain block {block['pain'][:60]!r} carries no quoted response"
            )
    return blocks


def _quote(lines: Sequence[str]) -> str:
    text = " ".join(line.strip() for line in lines).strip()
    text = text.strip('"').strip("\u201c\u201d").strip()
    return re.sub(r"\s+", " ", text)
