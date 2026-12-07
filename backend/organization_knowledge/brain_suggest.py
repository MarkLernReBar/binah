"""Prepare a reviewable statement and filing suggestion from a knowledge source.

An optional workspace model selects a source sentence and proposes draft metadata.
Text rules provide the draft when that model is unavailable. For shared intake Jev
judges the primary category separately. A private suggestion stays out of that call.
The reviewer controls the saved placement and publication.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable, Sequence

from .brain_category import CATEGORY_CRITERIA, CategoryDecision, choose_category

logger = logging.getLogger(__name__)

#: (category value, page type name, default folder, label, keyword -> weight)
CATEGORY_VALUES = tuple(CATEGORY_CRITERIA)
CATEGORY_LABELS = {
    "company": "Company",
    "products": "Products",
    "customers-and-icp": "Customers and ICP",
    "messaging-and-voice": "Messaging and voice",
    "objections-and-competitors": "Objections and competitors",
    "playbooks": "Playbooks",
    "client-or-workspace": "By client or workspace",
}
_KEYWORDS: dict[str, tuple[str, ...]] = {
    "objections-and-competitors": (
        "objection", "competitor", "competitors", "pushback", "push back", "versus", " vs ",
        "alternative", "switching from", "too expensive", "already use", "compared to",
        "cheaper", "more expensive", "prospect says", "rebuttal", "battle card", "battlecard",
        "pivot to",
    ),
    "messaging-and-voice": (
        "tone", "voice", "messaging", "wording", "subject line", "tagline", "never say",
        "say instead", "sound like", "headline", "exclamation", "jargon", "phrase", "copy",
    ),
    "playbooks": (
        "playbook", "step 1", "first step", "then ", "qualification", "qualify", "handoff",
        "hand off", "runbook", "cadence", "follow up", "follow-up", "when a", "checklist",
        "within 15 minutes", "within an hour", "sla", "escalate", "process",
    ),
    "products": (
        "pricing", "price", "package", "feature", "product", "plan includes", "plan ",
        "uptime", "integration", "integrates", "release", "roadmap", "per month", "per unit",
        "per seat", "license", "tier", "module",
    ),
    "customers-and-icp": (
        "customer", "customers", "icp", "ideal customer", "segment", "buyer", "persona",
        "property manager", "fit", "poor fit", "buying committee", "units", "fleet", "size",
        "industry", "vertical", "decision maker", "decision-maker",
    ),
    "client-or-workspace": (
        "client", "this account", "their team", "workspace", "account manager", "kickoff",
        "for this client", "their ", "renewal", "contract with",
    ),
    "company": (
        "our company", "we are", "we were", "founded", "headquarter", "mission", "values",
        "our team", "holiday", "office", "we use", "our policy", "company-wide", "culture",
    ),
}
_FOLDER_SHAPE = re.compile(r"^[a-z0-9][a-z0-9-]{0,99}$")

# --- personal versus shared -------------------------------------------------

_PERSONAL = re.compile(
    r"\b("
    r"i prefer|i'd prefer|i would prefer|i like|i love|i hate|i dislike|i don'?t like|"
    r"i do not like|i always|i never|i usually|i tend to|i want my|i'd rather|i would rather|"
    r"my preference|my preferences|my style|my signature|my inbox|my schedule|my calendar|"
    r"my morning|my notes|my own|for me\b|personally|remind me|call me|address me|"
    r"i sign off|i'm more comfortable|i am more comfortable|works best for me|"
    r"i work best|i don'?t want to see|show me"
    r")\b",
    re.I,
)
_SHARED = re.compile(
    r"\b(we|our|ours|us|the company|company-wide|everyone|the team|all reps|every rep|"
    r"our clients?|our customers?|the business|binah|as a company|policy)\b",
    re.I,
)


def classify_scope(text: str) -> tuple[str, str, bool]:
    """``(scope, reason, ambiguous)``. ``personal`` only when nothing speaks for the company."""

    personal = _PERSONAL.search(text or "")
    shared = _SHARED.search(text or "")
    if personal and not shared:
        return (
            "personal",
            f"It reads as your own preference (“{personal.group(0).lower()}”), "
            "so it stays private to you.",
            False,
        )
    if personal and shared:
        return (
            "shared",
            "It mixes your own preference with the company's. "
            "Check that it is meant for everyone.",
            True,
        )
    return "shared", "It reads as something the whole company should remember.", False


# --- statement, title, category (deterministic) -----------------------------

_FILLER = re.compile(
    r"^(thanks|thank you|yeah|yep|okay|ok|sure|right|hi|hello|hey|so|um|uh|well|great|cool|"
    r"sounds good|got it|alright|anyway|good morning|good afternoon)\b",
    re.I,
)
_SIGNAL = re.compile(
    r"\b(will|must|always|never|agreed|decided|decision|require[sd]?|prefer[s]?|promise[sd]?|"
    r"commit(?:s|ted)?|guarantee[sd]?|price[sd]?|pricing|cost[s]?|includes?|within|policy|"
    r"rule|standard|default|only|every|each|should|need[s]? to|is|are)\b",
    re.I,
)
_NUMBERISH = re.compile(r"[$€£]\s?\d|\d+\s?%|\b\d[\d,.]*\b")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
_SPEAKER_PREFIX = re.compile(r"^[A-Z][\w.'’-]*(?:\s[A-Z][\w.'’-]*){0,3}\s*:\s*")


def _sentences(text: str) -> list[str]:
    out = []
    for piece in _SENTENCE_SPLIT.split(text or ""):
        piece = _SPEAKER_PREFIX.sub("", piece.strip()).strip(" -•*#>\t")
        if piece:
            out.append(piece)
    return out


def _trim_words(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:- ")
    return f"{cut}…"


def key_statement(text: str, *, limit: int = 360) -> str:
    """The one sentence most worth remembering. Never invents words."""

    candidates = _sentences(text)
    if not candidates:
        return ""
    best, best_score = candidates[0], -1.0
    for index, sentence in enumerate(candidates[:60]):
        if _FILLER.match(sentence) or sentence.endswith("?"):
            continue
        words = len(sentence.split())
        if words < 4:
            continue
        score = 0.0
        score += 2.0 if 8 <= words <= 45 else 0.5
        score += 1.5 if _NUMBERISH.search(sentence) else 0.0
        score += min(len(_SIGNAL.findall(sentence)), 3) * 0.8
        score -= index * 0.03
        if score > best_score:
            best, best_score = sentence, score
    return _trim_words(_strip_lead_in(best), limit)


_LEAD_IN = re.compile(r"^[^:\d]{8,80}:\s+(?P<rest>\S.{24,})$")


def _strip_lead_in(sentence: str) -> str:
    """"A few reminders from the review: every demo gets a reply" -> "Every demo gets a reply"."""

    match = _LEAD_IN.match(sentence)
    if not match:
        return sentence
    rest = match.group("rest").strip()
    return rest[0].upper() + rest[1:]


def suggest_title(text: str, hint: str = "") -> str:
    if hint.strip():
        return _trim_words(hint.strip(), 90)
    heading = re.search(r"^\s*#{1,3}\s+(.+)$", text or "", re.M)
    if heading:
        return _trim_words(heading.group(1).strip(), 90)
    sentence = key_statement(text, limit=140)
    words = sentence.rstrip(".!…").split()
    return _trim_words(" ".join(words[:10]), 90) if words else ""


def classify_category(text: str, hint: str = "") -> tuple[str, str, float]:
    """``(category, matched words, strength 0-1)``. Defaults to company with strength 0."""

    haystack = f" {hint} {text} ".lower()
    best, best_hits, best_score = "company", [], 0.0
    for category, words in _KEYWORDS.items():
        hits = [word.strip() for word in words if word in haystack]
        score = float(len(hits))
        if score > best_score:
            best, best_hits, best_score = category, hits, score
    strength = min(best_score / 3.0, 1.0)
    return best, ", ".join(best_hits[:3]), strength


# --- related facts ----------------------------------------------------------

_STOP = frozenset(
    "a an and are as at be by for from has have in is it its of on or that the their this to "
    "was we were will with our your you they them can not no do does".split()
)
_WORD = re.compile(r"[a-z0-9$%][a-z0-9$%.,'’-]*", re.I)
_NEGATION = re.compile(r"\b(no|not|never|don'?t|doesn'?t|cannot|can'?t|won'?t|without|stopped)\b", re.I)
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _tokens(text: str) -> set[str]:
    return {
        word.lower().strip(".,'’-")
        for word in _WORD.findall(text or "")
        if word.lower() not in _STOP and len(word) > 1
    }


def _numbers(text: str) -> set[str]:
    return {number.replace(",", "") for number in _NUMBER.findall(text or "")}


def normalized(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9$%]+", " ", (text or "").lower()).split())


@dataclass(frozen=True)
class RelatedFact:
    claim_id: str
    page_slug: str
    page_title: str
    text: str
    observed_at: str
    source_ref: str
    relation: str  # duplicate | may_contradict | related
    status: str = "accepted"
    score: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "page_slug": self.page_slug,
            "page_title": self.page_title,
            "text": self.text,
            "observed_at": self.observed_at,
            "source_ref": self.source_ref,
            "relation": self.relation,
            "status": self.status,
        }


def relate(statement: str, rows: Iterable[dict[str, Any]], *, limit: int = 3) -> list[RelatedFact]:
    """Rank existing claims against a new statement. Lexical, so it never needs a model."""

    new_norm = normalized(statement)
    new_tokens = _tokens(statement)
    if not new_tokens:
        return []
    new_numbers = _numbers(statement)
    new_negated = bool(_NEGATION.search(statement))
    found: list[RelatedFact] = []
    for row in rows:
        old_text = str(row.get("text") or "")
        old_tokens = _tokens(old_text)
        if not old_tokens:
            continue
        overlap = len(new_tokens & old_tokens) / len(new_tokens | old_tokens)
        same = normalized(old_text) == new_norm
        old_numbers = _numbers(old_text)
        differs = (
            (new_numbers != old_numbers and bool(new_numbers or old_numbers))
            or new_negated != bool(_NEGATION.search(old_text))
        )
        if same or (overlap >= 0.85 and not differs):
            relation = "duplicate"
        elif overlap >= 0.3 and differs:
            relation = "may_contradict"
        elif overlap >= 0.45:
            relation = "related"
        else:
            continue
        found.append(
            RelatedFact(
                claim_id=str(row["claim_id"]),
                page_slug=str(row.get("page_slug") or ""),
                page_title=str(row.get("page_title") or ""),
                text=old_text,
                observed_at=str(row.get("observed_at") or ""),
                source_ref=str(row.get("source_ref") or ""),
                relation=relation,
                status=str(row.get("status") or "accepted"),
                score=1.0 if same else overlap,
            )
        )
    order = {"duplicate": 0, "may_contradict": 1, "related": 2}
    found.sort(key=lambda fact: (order[fact.relation], -fact.score))
    return found[:limit]


# --- the suggestion ---------------------------------------------------------


@dataclass
class Suggestion:
    category: str
    folder: str
    title: str
    statement: str
    scope: str
    scope_reason: str
    ambiguous: bool
    confidence: str
    reason: str
    engine: str  # "aria" | "keywords"
    fallback_reason: str = ""
    replaces: list[str] = field(default_factory=list)
    statement_source: str = "source_sentence"
    category_decision: CategoryDecision | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "statement_source": self.statement_source,
            "category_decision": asdict(self.category_decision) if self.category_decision else None,
            "category": self.category,
            "category_label": CATEGORY_LABELS[self.category],
            "folder": self.folder,
            "title": self.title,
            "statement": self.statement,
            "scope": self.scope,
            "scope_reason": self.scope_reason,
            "ambiguous": self.ambiguous,
            "confidence": self.confidence,
            "reason": self.reason,
            "engine": self.engine,
            "fallback_reason": self.fallback_reason,
            "replaces": list(self.replaces),
        }


Completion = Callable[[str, str], str]

_SYSTEM = (
    "You file knowledge into a company's wiki (its Brain). Read the text and reply with ONE "
    "JSON object, no prose, with keys: category, folder, title, statement, scope, replaces, "
    "reason.\n"
    f"- category: exactly one of {', '.join(CATEGORY_VALUES)}.\n"
    "- folder: a short lowercase-kebab-case sub-topic inside the category (letters, digits, "
    "hyphens, at most 40 characters). Reuse one of the existing folders when it fits.\n"
    "- title: what a teammate would search for, at most 12 words.\n"
    "- statement: the single most important fact as one clear sentence taken from the text. "
    "Do not invent anything the text does not say.\n"
    "- scope: 'personal' if it is only one person's own preference or working style, "
    "otherwise 'shared'.\n"
    "- replaces: ids from the candidate list that this new text makes outdated, else [].\n"
    "- reason: one short sentence on why this category and folder."
)


def _ask(completion: Completion, *, text: str, hint: str, folders: Sequence[str], related: Sequence[RelatedFact]) -> dict | None:
    candidates = "\n".join(
        f"- id={fact.claim_id}: {fact.text[:220]}" for fact in related if fact.relation != "duplicate"
    )
    user = (
        f"Existing folders: {', '.join(folders[:30]) or 'none yet'}\n"
        f"Title hint: {hint or 'none'}\n"
        f"Candidate existing facts:\n{candidates or '- none'}\n\n"
        f"TEXT:\n{text[:6000]}"
    )
    raw = completion(_SYSTEM, user)
    match = re.search(r"\{.*\}", raw or "", re.S)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(0))
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _kebab(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")[:40].strip("-")


def suggest(
    *,
    text: str,
    title_hint: str = "",
    folders: Sequence[str] = (),
    related: Sequence[RelatedFact] = (),
    completion: Completion | None = None,
    unavailable_reason: str = "",
    organization_id: str | None = None,
) -> Suggestion:
    """Extract a source statement, then judge its category for workspace-scoped shared intake."""

    category, matched, strength = classify_category(text, title_hint)
    statement = key_statement(text)
    statement_source = "source_sentence"
    own_category, own_matched, own_strength = classify_category(statement, title_hint)
    if own_matched:
        # A long block can mention several topics; the sentence worth remembering decides.
        category, matched, strength = own_category, own_matched, own_strength
    title = suggest_title(text, title_hint)
    scope, scope_reason, ambiguous = classify_scope(f"{statement}\n{text[:2000]}")
    confidence = "high" if strength >= 1.0 else "medium" if strength >= 0.34 else "low"
    reason = (
        f"Matched {matched}." if matched else "Nothing in it points to one place, so it starts under Company."
    )
    engine, fallback_reason, replaces = "keywords", unavailable_reason, []
    answer = None
    if completion is not None:
        try:
            answer = _ask(completion, text=text, hint=title_hint, folders=folders, related=related)
        except Exception as exc:  # noqa: BLE001 - a model failure must degrade, never break Add Knowledge
            logger.warning("brain suggestion model call failed: %s", type(exc).__name__)
            fallback_reason = f"Aria could not read it just now ({type(exc).__name__})."
        else:
            if answer is None:
                fallback_reason = "Aria's answer could not be read."
    if answer is not None:
        engine, fallback_reason = "aria", ""
        model_category = str(answer.get("category") or "").strip()
        if model_category in CATEGORY_VALUES:
            category = model_category
            confidence = "high" if strength >= 0.34 or confidence == "high" else "medium"
        model_statement = " ".join(str(answer.get("statement") or "").split())
        # Keep the whole source sentence, including qualifications or negations outside a quote.
        if 10 <= len(model_statement) <= 420:
            for sentence in _sentences(text):
                if len(sentence) <= 420 and model_statement in " ".join(sentence.split()):
                    statement = sentence
                    statement_source = "workspace_model"
                    break
        if statement_source != "workspace_model":
            fallback_reason = "The workspace model did not select a verifiable source sentence."
        model_title = " ".join(str(answer.get("title") or "").split())
        if model_title and len(model_title) <= 120 and not title_hint.strip():
            title = _trim_words(model_title, 90)
        model_reason = " ".join(str(answer.get("reason") or "").split())
        if model_reason and model_category in CATEGORY_VALUES:
            reason = _trim_words(model_reason, 200)
        allowed = {fact.claim_id for fact in related if fact.relation != "duplicate"}
        model_replaces = answer.get("replaces")
        if isinstance(model_replaces, list):
            replaces = [item for item in model_replaces if isinstance(item, str) and item in allowed][:1]
        if str(answer.get("scope") or "").lower() == "personal":
            scope = "personal"
            scope_reason = "Aria read it as your own preference, so it stays private to you."
            ambiguous = False
    folder = ""
    if answer is not None:
        candidate = _kebab(answer.get("folder"))
        if candidate and _FOLDER_SHAPE.fullmatch(candidate):
            folder = candidate
    if scope == "shared" and statement_source == "workspace_model":
        selected_scope, selected_reason, selected_ambiguous = classify_scope(statement)
        if selected_scope == "personal":
            scope, scope_reason, ambiguous = selected_scope, selected_reason, selected_ambiguous
    category_decision = None
    if organization_id and scope == "shared":
        category_decision = choose_category(organization_id, statement=statement, title=title_hint)
        if category_decision.status == "suggested":
            assert category_decision.choice is not None
            if category != category_decision.choice:
                folder = ""
            category = category_decision.choice
            confidence = "high" if (category_decision.probability or 0) >= 0.9 else "medium"
            reason = f"Jev suggested {CATEGORY_LABELS[category]} for the extracted statement."
    if not folder:
        folder = category
    return Suggestion(
        category=category,
        folder=folder,
        title=title,
        statement=statement,
        scope=scope,
        scope_reason=scope_reason,
        ambiguous=ambiguous,
        confidence=confidence,
        reason=reason,
        engine=engine,
        statement_source=statement_source,
        category_decision=category_decision,
        fallback_reason=fallback_reason,
        replaces=replaces,
    )


def ensure_shareable(statement: str, body: str = "") -> None:
    """Refuse to propose a person's private preference as company knowledge."""

    scope, _reason, ambiguous = classify_scope(f"{statement}\n{body[:2000]}")
    if scope == "personal" and not ambiguous:
        from .services import KnowledgeServiceError

        raise KnowledgeServiceError(
            "This reads as your own preference, so it cannot be added to the shared Brain. "
            "Keep it for yourself, or say it as a company rule (for example “We never use "
            "exclamation marks in subject lines”)."
        )


# --- the organisation's own model -------------------------------------------


def organization_completion(organization: Any, *, timeout: float = 14.0) -> tuple[Completion | None, str]:
    """A one-shot JSON completion through the org's configured provider, or the reason it is not.

    Only OpenAI-compatible providers (OpenAI, OpenRouter, Nebius, any ``base_url`` provider)
    are called. Anything else returns ``(None, reason)`` and the caller uses keywords.
    """

    from .ports import resolve_completion_endpoint

    # The owning surface resolves the organisation's model and registers it as a port
    # (``ai_agents.brain_ports``); this module never imports ``ai_agents``.
    config, reason = resolve_completion_endpoint(organization)
    if config is None or not config.api_key:
        return None, reason or "Aria's model is not switched on for this workspace."
    if config.provider == "anthropic" and not config.base_url:
        return None, "Quick suggestions are not available on this provider yet."
    base = (config.base_url or "https://api.openai.com/v1").rstrip("/")
    model = config.model

    def complete(system: str, user: str) -> str:
        import httpx

        response = httpx.post(
            f"{base}/chat/completions",
            headers={"Authorization": f"Bearer {config.api_key}"},
            json={
                "model": model,
                "temperature": 0,
                "max_tokens": 500,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            },
            timeout=httpx.Timeout(timeout),
        )
        response.raise_for_status()
        data = response.json()
        return str(data["choices"][0]["message"]["content"] or "")

    return complete, ""


def when(value: Any) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value or "")
