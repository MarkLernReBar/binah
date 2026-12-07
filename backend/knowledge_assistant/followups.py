"""A follow-up starts from the page the answer already cited, read BY ID.

Ported from ``ai_agents/aria_brain_followups.py``. The round that produced it is
worth restating, because the failure it fixed is the failure every assistant
search path invites:

The operator said "this is wrong" and the next turn ran a new, narrower Brain
read. That read matched 0 of 4,257 claims, and Aria then retracted her own
sourced answer ("I can't substantiate the list of four I gave") although the
accepted pages she cited one turn earlier still held it.

So the rule here is closed and server-side:

* the page the last answer cited is read again BY ID, so a miss of a new search
  can never overrule it;
* the reply says what that page states, with its citation;
* it asks what is wrong and offers a correction note for review (the note path
  files a proposal; nothing changes in the Brain until a person approves it);
* it states no retraction and no apology, and never repeats the earlier answer
  word for word.

``classify_brain_challenge`` decides only whether a message disputes the last
answer. The caller decides whether a page was cited at all: a challenge to an
answer that cited no accepted page is left alone rather than answered from
nothing.

The two classifiers and the two answer builders are pure: they take text and a
``read_page`` callable, so they are testable without a database and cannot widen
a scope by themselves.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence

from .citations import CitedPage, cited_pages
from organization_knowledge.current_evidence import current_claims

BRAIN_CHALLENGE_RULE = "brain_challenge_followup"
BRAIN_PROVENANCE_RULE = "brain_provenance_followup"
CHALLENGE_FOLLOWUP_KIND = "challenge"
PROVENANCE_FOLLOWUP_KIND = "provenance"

_PROVENANCE_FOLLOWUP_RE = re.compile(
    r"^\W*(?:"
    r"(?:how|where)\s+did\s+you\s+(?:get|find|learn|know|pull|read)\s+"
    r"(?:this|that|it|these|those|that\s+(?:answer|info|information|fact|claim))"
    r"|where\s+(?:does|did)\s+(?:this|that|it|that\s+(?:answer|info|information|fact|claim))\s+come\s+from"
    r"|what(?:'s|’s|s|\s+is|\s+are)?\s+(?:the\s+|your\s+)?"
    r"(?:source|sources|citation|citations|provenance|page|pages)\s+"
    r"(?:for|of|behind|on)\s+(?:this|that|it|these|those|your\s+(?:last\s+)?answer)"
    r"|which\s+(?:brain\s+)?(?:page|pages|source|sources|document|documents)\s+"
    r"(?:did\s+(?:this|that|it)\s+come\s+from|(?:is|are)\s+(?:this|that|it)\s+(?:from|on)|did\s+you\s+(?:use|read|cite))"
    r"|how\s+do\s+you\s+know\s+(?:this|that|it)"
    r"|who\s+(?:wrote|authored|owns|verified|approved)\s+(?:this|that|it|that\s+page|those\s+pages)"
    r"|when\s+was\s+(?:this|that|it|that\s+page)\s+(?:last\s+)?(?:updated|saved|verified|written)"
    r")\s*[?.!]*\s*$",
    re.IGNORECASE,
)

# Words that carry the dispute itself, never the subject of it.
_DISPUTE_WORDS = (
    r"wrong|incorrect|inaccurate|mistaken|false|untrue|outdated|out of date|off|bogus|nonsense"
    r"|not (?:right|correct|true|accurate|quite right)"
    r"|(?:is|are|was|were)(?:n't|n’t) (?:right|correct|true|accurate)"
    r"|that(?:'|’)?s not (?:what|how|true|right|correct)"
)
_DISPUTE_RE = re.compile(rf"\b(?:{_DISPUTE_WORDS})\b", re.IGNORECASE)
# A question that merely contains the word ("what is wrong with the sequence?")
# is not a dispute of the last answer.
_QUESTION_LEAD_RE = re.compile(
    r"^\W*(?:what|why|how|which|who|where|when|is there|are there|can you|could you|do you|does)\b",
    re.IGNORECASE,
)
# A correction that names no dispute word: "No, Buildium is not a competitor."
_CORRECTION_LEAD_RE = re.compile(
    r"^\W*(?:no|nope|nah|actually|incorrect|hmm)\b[\s,.!:-]+\S", re.IGNORECASE
)
_DENIAL_RE = re.compile(
    r"\b(?:is|are|was|were|do|does|did)(?:n't|n’t| not)\b|\bnot a\b|\bnever\b", re.IGNORECASE
)
_MAX_CHALLENGE_WORDS = 45

_STOP = frozenset(
    "this that these those they them their there then than what when where which while with from "
    "have has had been being were was are is not isn't aren't wasn't don't doesn't didn't does did "
    "your you you're ours our out into also just like very really only some such about because "
    "wrong incorrect inaccurate mistaken false right correct true actually please".split()
)

_FIELD_LINE_RE = re.compile(
    r"^\s*[-*]?\s*(?:domain|url|website|slug|id|type|status|source|category|tags?|filed under)\s*:\s*\S.*$",
    re.IGNORECASE,
)
_WIKI_LINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")


def classify_brain_challenge(text: object) -> bool:
    """Whether the message disputes the answer just given ("this is wrong", "that's not right").

    The test is the structure of the message, not one wording: a short statement
    that carries a dispute word, or opens with a plain no/actually and denies
    something. A question that merely holds the word is not a dispute.
    """

    body = " ".join(str(text or "").split())
    if not body or len(body.split()) > _MAX_CHALLENGE_WORDS:
        return False
    if _QUESTION_LEAD_RE.match(body):
        return False
    if _DISPUTE_RE.search(body):
        return True
    return bool(_CORRECTION_LEAD_RE.match(body) and _DENIAL_RE.search(body))


def classify_brain_provenance_followup(text: object) -> bool:
    """Whether the message asks how or where the answer just given came from."""

    body = " ".join(str(text or "").split())
    if not body or len(body.split()) > 25:
        return False
    return _PROVENANCE_FOLLOWUP_RE.match(body) is not None


def followup_kind(text: object) -> str:
    """``challenge``, ``provenance`` or ``""`` for one operator message."""

    if classify_brain_provenance_followup(text):
        return PROVENANCE_FOLLOWUP_KIND
    if classify_brain_challenge(text):
        return CHALLENGE_FOLLOWUP_KIND
    return ""


def subject_terms(text: str) -> set[str]:
    """The content words of a message: what it is about, without filler or dispute words."""

    return {
        word
        for word in re.findall(r"[a-z0-9][a-z0-9'’-]{3,}", str(text or "").lower())
        if word not in _STOP
    }


def _plain_markup(line: str) -> str:
    """Wiki links read as their label; bold markers and bare label lines go."""

    line = _WIKI_LINK_RE.sub(lambda m: (m.group(2) or m.group(1)).strip(), line)
    line = re.sub(r"\*\*([^*]+)\*\*", r"\1", line).replace("**", "")
    if re.fullmatch(
        r"(?:unknowns?|sources?|related|see also)\s*:?", line.strip(), re.IGNORECASE
    ):
        return ""
    return line.strip()


def _without_filing_note(text: str) -> str:
    """The page's own words, without the "Filed under ..." folder note the Brain appends."""

    return re.sub(r"\s*Filed under\b.*$", "", " ".join(text.split()), flags=re.IGNORECASE)


def plain_page_text(text: str) -> str:
    """A page's prose as a sentence: no headings, no raw field lines, no repeats."""

    kept: list[str] = []
    seen: set[str] = set()
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or _FIELD_LINE_RE.match(line):
            continue
        line = re.sub(r"^[-*\u2022]\s+", "", line)
        line = _plain_markup(line)
        if not line:
            continue
        key = re.sub(r"\W+", " ", line).casefold().strip()
        if key in seen:
            continue
        seen.add(key)
        kept.append(line)
    return _without_filing_note(" ".join(kept))


def _clip(text: str, limit: int) -> str:
    body = " ".join(str(text or "").split())
    if len(body) <= limit:
        return body
    clipped = body[:limit]
    last_space = clipped.rfind(" ")
    if last_space > limit * 0.5:
        clipped = clipped[:last_space]
    return clipped.rstrip(" ,;:.") + "\u2026"


def _sentences(text: str) -> list[str]:
    return [
        part.strip()
        for part in re.split(r"(?<=[.!?])\s+", str(text or ""))
        if part.strip()
    ]


def _excerpt(page_text: str, user_terms: set[str], *, limit: int = 300) -> str:
    """The sentences of a page that bear on the dispute; the opening when none do."""

    plain = plain_page_text(page_text)
    sentences = _sentences(plain)
    if not sentences:
        return ""
    scored = sorted(
        (
            (len(subject_terms(sentence) & user_terms), index)
            for index, sentence in enumerate(sentences)
        ),
        key=lambda item: (-item[0], item[1]),
    )
    best = [index for score, index in scored[:2] if score > 0]
    chosen = [sentences[index] for index in sorted(best)] if best else sentences[:2]
    return _clip(" ".join(chosen), limit)


def _statement(user_text: str) -> str:
    """The operator's own claim, without the opening dispute words, or ``""`` when there is none."""

    body = " ".join(str(user_text or "").split())
    rest = _DISPUTE_RE.sub(" ", body)
    rest = re.sub(
        r"^\W*(?:no|nope|nah|actually|hmm|but)\b[\s,.!:-]*", "", rest, flags=re.IGNORECASE
    )
    rest = re.sub(
        r"\b(?:this|that|it)(?:'s|’s| is)?\b", " ", rest, count=1, flags=re.IGNORECASE
    )
    rest = " ".join(rest.split()).strip(" ,.;:!-")
    # Four content words are a claim; fewer are only the dispute.
    return body if len(subject_terms(rest)) >= 3 else ""


def accepted_role_names(page: Mapping[str, object]) -> list[str]:
    """The roles a read page holds as knowledge: accepted and current, never proposed.

    The Brain read already returns accepted role names as strings. A full role
    entry (``{role, status, ...}``) is also accepted here, and only its accepted,
    current ones count, so a role no person confirmed never reaches an answer.
    """

    from organization_knowledge.brain_ontology import accepted_roles

    found: list[str] = []
    for entry in page.get("roles") or ():
        if isinstance(entry, str):
            names = [entry] if entry and entry != "unknown" else []
        elif isinstance(entry, Mapping):
            names = accepted_roles([entry])
        else:
            names = []
        found.extend(name for name in names if name not in found)
    return found


def page_text(page: Mapping[str, object]) -> str:
    return "\n".join(fact.text for fact in current_claims(page))


def _pages_for_turn(previous_answers: Sequence[str]) -> list[CitedPage]:
    """The cited pages of the newest answer that cited any, in printed order."""

    for answer in previous_answers:
        cited = cited_pages(answer)
        if cited:
            return cited
    return []


def challenge_answer(
    user_text: str,
    previous_answers: Sequence[str],
    read_page: Callable[[str], Mapping[str, object] | None],
) -> str:
    """The reply to a dispute of a cited answer, or ``""`` when no accepted page was cited.

    ``previous_answers`` is newest first; the dispute is about the first one that
    cited a page. ``read_page`` returns the accepted page for a Brain id (title,
    body, claims) or ``None``; the page is the starting point, so a missing read
    only changes what is quoted, never what is claimed.
    """

    cited = _pages_for_turn(previous_answers)
    if not cited:
        return ""
    user_terms = subject_terms(user_text)
    shown: list[tuple[CitedPage, str]] = []
    documents: list[CitedPage] = []
    for page in cited[:3]:
        record = read_page(page.page_id) if page.page_id else None
        text = _excerpt(page_text(record), user_terms) if record else ""
        if text:
            shown.append((page, text))
        elif record:
            documents.append(page)
    # The pages that bear on the dispute come first; at most two are quoted.
    shown.sort(key=lambda item: -len(subject_terms(item[1]) & user_terms))
    lines: list[str] = []
    for index, (page, text) in enumerate(shown[:2]):
        lead = "The page my last answer used says" if index == 0 else "The other page it used says"
        lines.append(f"{lead}: {text} {page.citation}")
    if not lines and documents:
        links = "; ".join(page.citation for page in documents)
        lines.append(f"I could open {links}, but found no current sourced claim to quote.")
    if not lines:
        names = "; ".join(page.citation for page in cited[:3])
        lines.append(
            f"My last answer used {names}. I could not open "
            f"{'it' if len(cited) == 1 else 'them'} again just now, so I cannot quote "
            f"{'it' if len(cited) == 1 else 'them'}."
        )
    claim = _statement(user_text)
    if claim:
        lines.append(f"You told me: “{claim[:200]}”. I have changed nothing in the Brain.")
        lines.append(
            "Want me to file a correction note with that for review? An administrator "
            "must approve it before it changes the Brain."
        )
    else:
        lines.append(
            "What part of it is wrong? Tell me, and I can file a correction note for review. "
            "Nothing changes in the Brain until an administrator approves it."
        )
    return "\n\n".join(lines)


def provenance_followup_answer(
    user_text: str,
    previous_answers: Sequence[str],
    read_page: Callable[[str], Mapping[str, object] | None],
    read_provenance: Callable[[str], Mapping[str, object] | None] | None = None,
) -> str:
    """The reply to "how did you get this?" about the immediately preceding cited answer."""

    if not previous_answers:
        return ""
    cited = cited_pages(previous_answers[0])
    if not cited:
        return ""
    user_terms = subject_terms(user_text)
    lines: list[str] = []
    for index, page in enumerate(cited[:3]):
        record = read_page(page.page_id) if page.page_id else None
        prov = (
            read_provenance(page.ref)
            if read_provenance is not None and page.ref
            else None
        )
        meta_parts: list[str] = []
        if isinstance(prov, Mapping):
            owner = str(prov.get("owner") or "").strip()
            source = str(prov.get("source") or "").strip()
            saved_at = str(prov.get("saved_at") or "").strip()
            if owner:
                meta_parts.append(f"owner: {owner}")
            if source:
                meta_parts.append(f"source: {source}")
            if saved_at:
                meta_parts.append(f"saved: {saved_at[:10]}")
        excerpt = _excerpt(page_text(record), user_terms) if record else ""
        lead = "My last answer came from" if index == 0 else "It also drew on"
        meta_suffix = f" ({', '.join(meta_parts)})" if meta_parts else ""
        if excerpt:
            lines.append(f"{lead} {page.citation}{meta_suffix}: {excerpt} {page.citation}")
        else:
            lines.append(f"{lead} {page.citation}{meta_suffix}.")
    return "\n\n".join(lines)


def answer_followup(
    *,
    user_text: str,
    previous_answers: Sequence[str],
    read_page: Callable[[str], Mapping[str, object] | None],
    read_provenance: Callable[[str], Mapping[str, object] | None] | None = None,
) -> tuple[str, str]:
    """``(kind, reply)`` for one operator message; ``("", "")`` when it is neither follow-up.

    The kind is what the receipt records, so "the answer was challenged" and "the
    operator asked where it came from" are distinguishable after the fact without
    reading the conversation.
    """

    kind = followup_kind(user_text)
    if kind == PROVENANCE_FOLLOWUP_KIND:
        return kind, provenance_followup_answer(
            user_text, previous_answers, read_page, read_provenance
        )
    if kind == CHALLENGE_FOLLOWUP_KIND:
        return kind, challenge_answer(user_text, previous_answers, read_page)
    return "", ""


__all__ = [
    "BRAIN_CHALLENGE_RULE",
    "BRAIN_PROVENANCE_RULE",
    "CHALLENGE_FOLLOWUP_KIND",
    "PROVENANCE_FOLLOWUP_KIND",
    "accepted_role_names",
    "answer_followup",
    "challenge_answer",
    "classify_brain_challenge",
    "classify_brain_provenance_followup",
    "followup_kind",
    "page_text",
    "plain_page_text",
    "provenance_followup_answer",
    "subject_terms",
]
