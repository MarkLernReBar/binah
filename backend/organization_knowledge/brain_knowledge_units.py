"""Dual-grain Question-Anchored Knowledge Units, 5-tier Epistemic Status Ladder,
Jev-gated Context-Exhaust Curation, EMA Importance Weights, and Demand Telemetry.

Unifies:
- UNIFIED-SLICE-1: Dual-grain knowledge model (Markdown ``BrainPage`` container for humans
  -> Question-Anchored ``BrainKnowledgeUnit`` records with ``canonical_question``,
  150-450 char ``distilled_answer``, deterministic ``state_key``, and ``purpose`` for agents/Jev).
- UNIFIED-SLICE-2: Hex-style 5-tier epistemic ladder (``verified``, ``supported``, ``learning``,
  ``contested``, ``debunked`` tombstone) with Jev corroboration/contradiction grading and
  mandatory runtime agent behavioral rules.
- UNIFIED-SLICE-3: Jev-gated Context-Exhaust curator (discovery shortcut routes, unguided
  ``learning`` units, streaming EMA ``importance_weight`` updates, and inline conflict attachment).
- UNIFIED-SLICE-4: 30-day retrieval popularity + daily sparklines and deterministic + Jev
  query routing (``fact_lookup``, ``broad_aggregation``, ``temporal_window``, ``contested_audit``).
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Literal, Mapping, Sequence

from django.db import transaction
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias

from .brain_visibility import page_is_visible, reader_identity
from .business_pages import PAGE_CATALOG
from .judgment import (
    CLIENT,
    DECISION_OK,
    ChoiceAnswer,
    ChoiceQuestion,
    JudgmentClient,
    NoulAnswer,
    NoulQuestion,
)
from .models import BrainClaim, BrainLink, BrainPage, BrainPageEdit
from .services import (
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _validate_context,
)

EpistemicStatus = Literal["verified", "supported", "learning", "contested", "debunked"]
KnowledgePurpose = Literal[
    "resource_routing",
    "copy_and_voice_rule",
    "domain_interpretation",
    "operational_metric",
]
QueryRouteKind = Literal[
    "fact_lookup",
    "broad_aggregation",
    "temporal_window",
    "contested_audit",
]

EPISTEMIC_STATUS_VALUES: tuple[EpistemicStatus, ...] = (
    "verified",
    "supported",
    "learning",
    "contested",
    "debunked",
)

#: Hex 4.0 5-tier epistemic contract: what each status means and how Aria must treat it.
EPISTEMIC_AGENT_RULES: dict[EpistemicStatus, str] = {
    "verified": "Backed by authored or human-verified context: rely on it directly.",
    "supported": "Corroborated across available sources: use it as a strong hint.",
    "learning": (
        "An unguided judgment call captured from prior agent work: use it as a lead to check, "
        "not an established fact."
    ),
    "contested": (
        "Sources disagree: investigate and disclose both interpretations or ask the operator "
        "which one to apply."
    ),
    "debunked": (
        "Shown to be wrong: retained only as a cautionary graph tombstone and excluded from search."
    ),
}

PURPOSE_BY_PAGE_TYPE: dict[str, KnowledgePurpose] = {
    "gtm-motion": "resource_routing",
    "sequence-pattern": "resource_routing",
    "talk-track": "resource_routing",
    "index": "resource_routing",
    "voice-and-rules": "copy_and_voice_rule",
    "guardrail": "copy_and_voice_rule",
    "messaging": "copy_and_voice_rule",
    "objection": "copy_and_voice_rule",
    "preference": "copy_and_voice_rule",
    "goal-metric": "operational_metric",
    "outcome": "operational_metric",
    "buying-signal": "operational_metric",
}

QUESTION_TEMPLATE_BY_PAGE_TYPE: dict[str, str] = {
    "company-description": "What does {title} do and who does it serve?",
    "product": "What is {title} and what core capabilities does it provide?",
    "pricing": "What is the pricing policy and guidance for {title}?",
    "icp": "Who qualifies under our Ideal Customer Profile ({title})?",
    "persona": "What defines the {title} buyer persona and their priorities?",
    "segment": "How is the {title} market segment defined and prioritized?",
    "competitor": "How do we compare and position against {title}?",
    "battle-card": "How do we win against {title} and handle their claims?",
    "positioning": "What is our core positioning on {title}?",
    "messaging": "What messaging framework applies to {title}?",
    "objection": "How should reps respond to the objection: {title}?",
    "voice-and-rules": "What voice, tone, and copy rules apply to {title}?",
    "guardrail": "What hard guardrail rules govern {title}?",
    "talk-track": "What is the recommended talk track for {title}?",
    "sequence-pattern": "How is the {title} sequence blueprint structured?",
    "goal-metric": "What is the measured status of {title}?",
    "buying-signal": "How do we detect and act on the buying signal: {title}?",
    "decision": "What was decided regarding {title}?",
    "preference": "What operator preference applies to {title}?",
    "conflict": "What sources disagree on {title}?",
}

DEFAULT_IMPORTANCE_WEIGHT = 0.5
DEFAULT_FEEDBACK_ALPHA = 0.2
IMPLICIT_FEEDBACK_ALPHA_FACTOR = 0.5
SPARKLINE_DAYS = 30
MAX_DISTILLED_ANSWER_CHARS = 420

_HEADING_SPLIT_RE = re.compile(r"(?m)^(#{1,3})\s+(.+?)\s*$")
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_BROAD_QUERY_RE = re.compile(
    r"(?i)\b(?:how\s+many|count\s+all|list\s+all|total\s+number\s+of|breakdown\s+of|inventory\s+of)\b"
)
_CONTESTED_QUERY_RE = re.compile(
    r"(?i)\b(?:contested|conflicting|contradict(?:ion|ing|s)?|disagree(?:ment|s)?|unverified\s+learning)\b"
)
_TEMPORAL_QUERY_RE = re.compile(
    r"(?i)\b(?:in|during|since|after|before|between|on|as\s+of)\s+"
    r"(?:(20\d{2})-(\d{2})(?:-(\d{2}))?|(january|february|march|april|may|june|july|august|september|october|november|december)\s+(20\d{2})|(20\d{2}))\b"
)

_MONTH_NUM: dict[str, int] = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}


@dataclass(frozen=True)
class BrainKnowledgeUnit:
    unit_id: str
    page_id: str
    page_slug: str
    page_type: str
    page_title: str
    canonical_question: str
    distilled_answer: str
    state_key: str
    purpose: KnowledgePurpose
    epistemic_status: EpistemicStatus
    agent_rule: str
    section_heading: str
    char_start: int
    char_end: int
    source_refs: list[Any] = field(default_factory=list)
    connected_facts: list[dict[str, str]] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    importance_weight: float = DEFAULT_IMPORTANCE_WEIGHT
    retrieval_count_30d: int = 0
    daily_sparkline_30d: list[int] = field(default_factory=lambda: [0] * SPARKLINE_DAYS)
    shortcut_route: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "unit_id": self.unit_id,
            "page_id": self.page_id,
            "page_slug": self.page_slug,
            "page_type": self.page_type,
            "page_title": self.page_title,
            "canonical_question": self.canonical_question,
            "distilled_answer": self.distilled_answer,
            "state_key": self.state_key,
            "purpose": self.purpose,
            "epistemic_status": self.epistemic_status,
            "agent_rule": self.agent_rule,
            "section_heading": self.section_heading,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "source_refs": list(self.source_refs),
            "connected_facts": list(self.connected_facts),
            "conflicts": list(self.conflicts),
            "importance_weight": self.importance_weight,
            "retrieval_count_30d": self.retrieval_count_30d,
            "daily_sparkline_30d": list(self.daily_sparkline_30d),
            "shortcut_route": self.shortcut_route,
        }


def _slugify_token(text: str) -> str:
    cleaned = _SLUG_CLEAN_RE.sub("_", str(text or "").strip().lower()).strip("_")
    return cleaned[:48] or "core"


def _clip_clean(text: str, limit: int = MAX_DISTILLED_ANSWER_CHARS) -> str:
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    cut = flat[: limit - 1].rsplit(" ", 1)[0] or flat[: limit - 1]
    return cut + "…"


def resolve_purpose(page: BrainPage) -> KnowledgePurpose:
    facets = page.facets if isinstance(page.facets, Mapping) else {}
    explicit = str(facets.get("purpose") or "").strip()
    if explicit in (
        "resource_routing",
        "copy_and_voice_rule",
        "domain_interpretation",
        "operational_metric",
    ):
        return explicit  # type: ignore[return-value]
    return PURPOSE_BY_PAGE_TYPE.get(page.page_type, "domain_interpretation")


def build_state_key(page: BrainPage, section_heading: str = "") -> str:
    facets = page.facets if isinstance(page.facets, Mapping) else {}
    explicit = str(facets.get("state_key") or "").strip()
    if explicit and not section_heading:
        return explicit
    domain = PAGE_CATALOG.get(page.page_type, ("Domain", "evergreen"))[0].lower()
    subject = _slugify_token(page.slug)
    aspect = _slugify_token(section_heading) if section_heading else _slugify_token(page.page_type)
    return f"{domain}:{subject}:{aspect}"


def build_canonical_question(page: BrainPage, section_heading: str = "") -> str:
    facets = page.facets if isinstance(page.facets, Mapping) else {}
    explicit = str(facets.get("canonical_question") or "").strip()
    if explicit and not section_heading:
        return explicit if explicit.endswith("?") else f"{explicit}?"
    if section_heading:
        heading = section_heading.strip()
        if heading.endswith("?"):
            return heading
        return f"What is our policy and guidance on {heading} ({page.title})?"
    title = str(page.title or page.slug).strip()
    if title.endswith("?"):
        return title
    template = QUESTION_TEMPLATE_BY_PAGE_TYPE.get(
        page.page_type, "What does our Company Brain state about {title}?"
    )
    return template.format(title=title)


def derive_epistemic_status(
    page: BrainPage,
    *,
    claims_count: int = 0,
    has_conflicts: bool = False,
) -> EpistemicStatus:
    """Map a BrainPage into Hex's 5-tier epistemic status ladder."""

    facets = page.facets if isinstance(page.facets, Mapping) else {}
    explicit = str(facets.get("epistemic_status") or "").strip().lower()
    if explicit == "debunked" or (
        page.status == BrainPage.Status.OPEN
        and "[debunked]" in str(page.retired_reason or "").lower()
    ):
        return "debunked"
    if has_conflicts or page.page_type == "conflict" or explicit == "contested":
        return "contested"
    if explicit == "learning" or page.confidence in ("unverified", "agent-inferred"):
        if page.last_verified is None:
            return "learning"
    if (
        page.author_kind == BrainPage.AuthorKind.AGENT
        and page.last_verified is None
        and not page.source_refs
        and claims_count == 0
    ):
        return "learning"
    if (
        explicit == "verified"
        or page.last_verified is not None
        or (page.confidence == "human-stated" and bool(page.source_refs or claims_count > 0))
    ):
        return "verified"
    return "supported"


def page_importance_weight(page: BrainPage) -> float:
    facets = page.facets if isinstance(page.facets, Mapping) else {}
    raw = facets.get("importance_weight")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return round(max(0.0, min(1.0, float(raw))), 4)
    return DEFAULT_IMPORTANCE_WEIGHT


def importance_multiplier(weight: float | None) -> float:
    """Cognee-style RRF multiplier: maps importance_weight in [0, 1] to [0.75, 1.25]."""

    val = DEFAULT_IMPORTANCE_WEIGHT if weight is None else max(0.0, min(1.0, float(weight)))
    return round(0.75 + 0.5 * val, 4)


def matching_shortcut_route(page: BrainPage, question: str) -> str | None:
    facets = page.facets if isinstance(page.facets, Mapping) else {}
    routes = facets.get("shortcut_routes")
    if not isinstance(routes, list) or not routes:
        return None
    q_words = {
        w
        for w in re.findall(r"[a-z0-9]{3,}", str(question or "").lower())
        if w not in {"what", "how", "who", "when", "where", "which", "does", "our", "the", "for"}
    }
    for item in routes:
        if not isinstance(item, Mapping):
            continue
        pattern = str(item.get("question_pattern") or "").lower()
        resource = str(item.get("winning_resource") or page.title).strip()
        p_words = set(re.findall(r"[a-z0-9]{3,}", pattern))
        if q_words and p_words and len(q_words & p_words) >= min(2, len(p_words)):
            return (
                f"I've answered this before — last time the correct answer came from "
                f"{resource} ({page.slug})."
            )
    return None


def compile_page_knowledge_units(
    page: BrainPage,
    *,
    claims: Sequence[str] = (),
    connected_facts: Sequence[dict[str, str]] = (),
    conflicts: Sequence[str] = (),
    retrieval_count_30d: int = 0,
    daily_sparkline_30d: Sequence[int] | None = None,
    question_hint: str = "",
) -> list[BrainKnowledgeUnit]:
    """Decompose a Markdown BrainPage + its claims into atomic Question-Anchored Knowledge Units."""

    body = str(page.body or "").strip()
    purpose = resolve_purpose(page)
    epistemic_status = derive_epistemic_status(
        page,
        claims_count=len(claims),
        has_conflicts=bool(conflicts),
    )
    agent_rule = EPISTEMIC_AGENT_RULES[epistemic_status]
    weight = page_importance_weight(page)
    sparkline = (
        list(daily_sparkline_30d)
        if daily_sparkline_30d is not None and len(daily_sparkline_30d) == SPARKLINE_DAYS
        else [0] * SPARKLINE_DAYS
    )
    shortcut = matching_shortcut_route(page, question_hint) if question_hint else None
    source_refs = list(page.source_refs) if isinstance(page.source_refs, list) else []

    matches = list(_HEADING_SPLIT_RE.finditer(body))
    units: list[BrainKnowledgeUnit] = []

    if not matches:
        distilled = _clip_clean(body or " ".join(claims) or page.title)
        units.append(
            BrainKnowledgeUnit(
                unit_id=f"{page.slug}#core",
                page_id=str(page.id),
                page_slug=page.slug,
                page_type=page.page_type,
                page_title=page.title,
                canonical_question=build_canonical_question(page),
                distilled_answer=distilled,
                state_key=build_state_key(page),
                purpose=purpose,
                epistemic_status=epistemic_status,
                agent_rule=agent_rule,
                section_heading="",
                char_start=0,
                char_end=len(body),
                source_refs=source_refs,
                connected_facts=list(connected_facts),
                conflicts=list(conflicts),
                importance_weight=weight,
                retrieval_count_30d=retrieval_count_30d,
                daily_sparkline_30d=sparkline,
                shortcut_route=shortcut,
            )
        )
        return units

    # Include any intro prose before the first markdown heading
    first_start = matches[0].start()
    intro = body[:first_start].strip()
    if intro:
        units.append(
            BrainKnowledgeUnit(
                unit_id=f"{page.slug}#overview",
                page_id=str(page.id),
                page_slug=page.slug,
                page_type=page.page_type,
                page_title=page.title,
                canonical_question=build_canonical_question(page),
                distilled_answer=_clip_clean(intro),
                state_key=build_state_key(page),
                purpose=purpose,
                epistemic_status=epistemic_status,
                agent_rule=agent_rule,
                section_heading="Overview",
                char_start=0,
                char_end=first_start,
                source_refs=source_refs,
                connected_facts=list(connected_facts),
                conflicts=list(conflicts),
                importance_weight=weight,
                retrieval_count_30d=retrieval_count_30d,
                daily_sparkline_30d=sparkline,
                shortcut_route=shortcut,
            )
        )

    for idx, match in enumerate(matches):
        heading_text = match.group(2).strip()
        sec_start = match.end()
        sec_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        sec_body = body[sec_start:sec_end].strip()
        if not sec_body:
            continue
        sec_slug = _slugify_token(heading_text)
        units.append(
            BrainKnowledgeUnit(
                unit_id=f"{page.slug}#{sec_slug}",
                page_id=str(page.id),
                page_slug=page.slug,
                page_type=page.page_type,
                page_title=page.title,
                canonical_question=build_canonical_question(page, heading_text),
                distilled_answer=_clip_clean(f"{heading_text}: {sec_body}"),
                state_key=build_state_key(page, heading_text),
                purpose=purpose,
                epistemic_status=epistemic_status,
                agent_rule=agent_rule,
                section_heading=heading_text,
                char_start=match.start(),
                char_end=sec_end,
                source_refs=source_refs,
                connected_facts=list(connected_facts),
                conflicts=list(conflicts),
                importance_weight=weight,
                retrieval_count_30d=retrieval_count_30d,
                daily_sparkline_30d=sparkline,
                shortcut_route=shortcut,
            )
        )

    if not units:
        units.append(
            BrainKnowledgeUnit(
                unit_id=f"{page.slug}#core",
                page_id=str(page.id),
                page_slug=page.slug,
                page_type=page.page_type,
                page_title=page.title,
                canonical_question=build_canonical_question(page),
                distilled_answer=_clip_clean(body or page.title),
                state_key=build_state_key(page),
                purpose=purpose,
                epistemic_status=epistemic_status,
                agent_rule=agent_rule,
                section_heading="",
                char_start=0,
                char_end=len(body),
                source_refs=source_refs,
                connected_facts=list(connected_facts),
                conflicts=list(conflicts),
                importance_weight=weight,
                retrieval_count_30d=retrieval_count_30d,
                daily_sparkline_30d=sparkline,
                shortcut_route=shortcut,
            )
        )
    return units


def select_best_unit_for_question(
    units: Sequence[BrainKnowledgeUnit], question: str
) -> BrainKnowledgeUnit:
    """Pick the section unit on a page that best matches the query words."""

    if len(units) == 1:
        return units[0]
    q_tokens = set(re.findall(r"[a-z0-9]{3,}", str(question or "").lower()))
    if not q_tokens:
        return units[0]
    best_unit = units[0]
    best_overlap = -1
    for unit in units:
        u_tokens = set(
            re.findall(
                r"[a-z0-9]{3,}",
                f"{unit.canonical_question} {unit.section_heading} {unit.distilled_answer}".lower(),
            )
        )
        overlap = len(q_tokens & u_tokens)
        if overlap > best_overlap:
            best_overlap = overlap
            best_unit = unit
    return best_unit


def collect_inline_conflicts_for_pages(
    context: KnowledgeRequestContext,
    pages: Sequence[BrainPage],
) -> dict[str, list[str]]:
    """Attach active conflict explanations and state-key disagreements onto page slugs."""

    if not pages:
        return {}
    alias = current_tenant_db_alias()
    page_ids = [p.id for p in pages if getattr(p, "id", None) is not None]
    slug_by_id = {p.id: p.slug for p in pages if getattr(p, "id", None) is not None}
    conflicts_by_slug: dict[str, list[str]] = {p.slug: [] for p in pages}

    if page_ids:
        # 1. Explicit conflict pages linked via BrainLink
        links = (
            BrainLink.objects.using(alias)
            .for_organization(context.organization_id)
            .filter(
                source_page__status=BrainPage.Status.ACCEPTED,
                target_page__status=BrainPage.Status.ACCEPTED,
            )
            .filter(source_page_id__in=page_ids)
            .select_related("target_page")
        )
        for link in links:
            target = link.target_page
            if target.page_type == "conflict" or link.predicate == "conflicts_with":
                slug = slug_by_id.get(link.source_page_id, "")
                msg = f"Contested by [[{target.title}]] ({target.slug}): {_clip_clean(target.body, 180)}"
                if slug and msg not in conflicts_by_slug[slug]:
                    conflicts_by_slug[slug].append(msg)

        incoming_conflicts = (
            BrainLink.objects.using(alias)
            .for_organization(context.organization_id)
            .filter(
                source_page__status=BrainPage.Status.ACCEPTED,
                target_page__status=BrainPage.Status.ACCEPTED,
                target_page_id__in=page_ids,
            )
            .select_related("source_page")
        )
        for link in incoming_conflicts:
            src = link.source_page
            if src.page_type == "conflict" or link.predicate == "conflicts_with":
                slug = slug_by_id.get(link.target_page_id, "")
                msg = f"Contested by [[{src.title}]] ({src.slug}): {_clip_clean(src.body, 180)}"
                if slug and msg not in conflicts_by_slug[slug]:
                    conflicts_by_slug[slug].append(msg)

        # 2. Proposed edits held for contradiction or review
        pending_edits = (
            BrainPageEdit.objects.using(alias)
            .for_organization(context.organization_id)
            .filter(page_id__in=page_ids, status=BrainPageEdit.Status.PROPOSED)
        )
        for edit in pending_edits:
            slug = slug_by_id.get(edit.page_id, "")
            reason = str(edit.reason or "").strip()
            if slug and ("conflict" in reason.lower() or "contradict" in reason.lower()):
                msg = f"Pending contested edit ({edit.id}): {_clip_clean(reason, 160)}"
                if msg not in conflicts_by_slug[slug]:
                    conflicts_by_slug[slug].append(msg)

    # 3. Same state_key across multiple pages with diverging bodies
    by_state_key: dict[str, list[BrainPage]] = {}
    for page in pages:
        facets = page.facets if isinstance(page.facets, Mapping) else {}
        explicit_sk = str(facets.get("state_key") or "").strip()
        if explicit_sk:
            by_state_key.setdefault(explicit_sk, []).append(page)
    for sk, group in by_state_key.items():
        if len(group) < 2:
            continue
        bodies = {_clip_clean(p.body, 120) for p in group}
        if len(bodies) > 1:
            for p in group:
                peers = [other for other in group if other.slug != p.slug]
                for peer in peers:
                    msg = (
                        f"Disagrees on state_key '{sk}' with [[{peer.title}]] ({peer.slug}): "
                        f"{_clip_clean(peer.body, 140)}"
                    )
                    if msg not in conflicts_by_slug[p.slug]:
                        conflicts_by_slug[p.slug].append(msg)

    return {k: v for k, v in conflicts_by_slug.items() if v}


def collect_connected_facts_for_pages(
    context: KnowledgeRequestContext,
    pages: Sequence[BrainPage],
    *,
    max_per_page: int = 4,
) -> dict[str, list[dict[str, str]]]:
    """Load 1-hop outgoing and incoming typed edges for inline single-shot context."""

    if not pages:
        return {}
    alias = current_tenant_db_alias()
    page_ids = [p.id for p in pages if getattr(p, "id", None) is not None]
    if not page_ids:
        return {}
    slug_by_id = {p.id: p.slug for p in pages if getattr(p, "id", None) is not None}
    out: dict[str, list[dict[str, str]]] = {p.slug: [] for p in pages}

    links = (
        BrainLink.objects.using(alias)
        .for_organization(context.organization_id)
        .filter(
            source_page_id__in=page_ids,
            target_page__status=BrainPage.Status.ACCEPTED,
        )
        .select_related("target_page")
        .order_by("target_page__slug")
    )
    for link in links:
        src_slug = slug_by_id.get(link.source_page_id, "")
        if not src_slug or len(out[src_slug]) >= max_per_page:
            continue
        tgt = link.target_page
        out[src_slug].append(
            {
                "predicate": str(link.predicate or link.anchor_text or "references"),
                "target_slug": tgt.slug,
                "target_title": tgt.title,
                "summary": _clip_clean(tgt.body, 160),
            }
        )
    return {k: v for k, v in out.items() if v}


def record_page_retrieval_hit(
    context: KnowledgeRequestContext,
    *,
    slugs: Sequence[str],
    now: datetime | None = None,
) -> None:
    """Increment the daily 30-day retrieval counter in BrainPage.facets for matched slugs."""

    clean_slugs = sorted({str(s or "").strip() for s in slugs if str(s or "").strip()})
    if not clean_slugs:
        return
    alias = current_tenant_db_alias()
    day_key = (now or timezone.now()).date().isoformat()
    cutoff_key = ((now or timezone.now()).date() - timedelta(days=SPARKLINE_DAYS)).isoformat()

    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        pages = list(
            BrainPage.objects.using(alias)
            .for_organization(context.organization_id)
            .filter(slug__in=clean_slugs, status=BrainPage.Status.ACCEPTED)
            .order_by("id")
            .select_for_update(no_key=True, skip_locked=True)
        )
        for page in pages:
            facets = dict(page.facets) if isinstance(page.facets, Mapping) else {}
            daily = dict(facets.get("retrieval_counts_by_day") or {})
            daily = {k: int(v) for k, v in daily.items() if str(k) >= cutoff_key and isinstance(v, int)}
            daily[day_key] = daily.get(day_key, 0) + 1
            facets["retrieval_counts_by_day"] = daily
            page.facets = facets
            page.save(update_fields=["facets", "updated_at"])


def compute_retrieval_popularity_30d(
    page: BrainPage,
    *,
    today: date | None = None,
) -> tuple[int, list[int]]:
    """Return (retrieval_count_30d, daily_sparkline_30d[30]) for a BrainPage."""

    anchor = today or timezone.now().date()
    facets = page.facets if isinstance(page.facets, Mapping) else {}
    daily = facets.get("retrieval_counts_by_day")
    if not isinstance(daily, Mapping):
        return 0, [0] * SPARKLINE_DAYS
    sparkline: list[int] = []
    for offset in range(SPARKLINE_DAYS - 1, -1, -1):
        day_iso = (anchor - timedelta(days=offset)).isoformat()
        val = daily.get(day_iso, 0)
        sparkline.append(int(val) if isinstance(val, int) and val > 0 else 0)
    return sum(sparkline), sparkline


def update_unit_importance_weights(
    context: KnowledgeRequestContext,
    *,
    used_slugs: Sequence[str],
    rating_score: int | float,
    alpha: float = DEFAULT_FEEDBACK_ALPHA,
    implicit: bool = False,
) -> dict[str, Any]:
    """Streaming EMA importance_weight update on BrainPages that contributed to a turn/proposal."""

    _validate_context(context, write=True)
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)) or not (0.0 < float(alpha) <= 1.0):
        raise KnowledgeServiceError("alpha must be in range (0, 1]")
    if isinstance(rating_score, bool) or not isinstance(rating_score, (int, float)):
        raise KnowledgeServiceError("rating_score must be numeric")
    if isinstance(rating_score, int) and 1 <= rating_score <= 5:
        normalized_rating = (rating_score - 1) / 4.0
    elif 0.0 <= float(rating_score) <= 1.0:
        normalized_rating = float(rating_score)
    else:
        raise KnowledgeServiceError("rating_score must be an integer 1..5 or float 0.0..1.0")

    effective_alpha = float(alpha) * (IMPLICIT_FEEDBACK_ALPHA_FACTOR if implicit else 1.0)
    clean_slugs = sorted({str(s or "").strip() for s in used_slugs if str(s or "").strip()})
    if not clean_slugs:
        return {"updated_slugs": [], "weights": {}, "multipliers": {}}

    alias = current_tenant_db_alias()
    weights: dict[str, float] = {}
    multipliers: dict[str, float] = {}
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        pages = list(
            BrainPage.objects.using(alias)
            .for_organization(context.organization_id)
            .filter(slug__in=clean_slugs, status=BrainPage.Status.ACCEPTED)
            .order_by("id")
            .select_for_update(no_key=True, skip_locked=True)
        )
        for page in pages:
            prev = page_importance_weight(page)
            updated = max(0.0, min(1.0, prev + effective_alpha * (normalized_rating - prev)))
            new_w = round(updated, 4)
            facets = dict(page.facets) if isinstance(page.facets, Mapping) else {}
            facets["importance_weight"] = new_w
            page.facets = facets
            page.save(update_fields=["facets", "updated_at"])
            weights[page.slug] = new_w
            multipliers[page.slug] = importance_multiplier(new_w)

    return {
        "updated_slugs": sorted(weights),
        "weights": weights,
        "multipliers": multipliers,
    }


def mark_page_debunked(
    context: KnowledgeRequestContext,
    *,
    slug: str,
    reason: str,
) -> dict[str, Any]:
    """Mark a false belief as a 'debunked' cautionary tombstone so it leaves search and blocks re-learning."""

    _validate_context(context, write=True)
    clean_reason = str(reason or "").strip()
    if not clean_reason:
        raise KnowledgeServiceError("reason is required when debunking a page")
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        page = (
            BrainPage.objects.using(alias)
            .for_organization(context.organization_id)
            .select_for_update()
            .filter(slug=str(slug or "").strip())
            .first()
        )
        if page is None:
            raise KnowledgeServiceError("no page with that slug")
        facets = dict(page.facets) if isinstance(page.facets, Mapping) else {}
        facets["epistemic_status"] = "debunked"
        facets["debunked_reason"] = clean_reason
        state_key = build_state_key(page)
        facets["state_key"] = state_key
        page.facets = facets
        page.status = BrainPage.Status.OPEN
        page.retired_reason = f"[debunked] {clean_reason}"
        page.retired_by = str(context.actor_id)
        page.save(update_fields=["facets", "status", "retired_reason", "retired_by", "updated_at"])
        return {
            "page_id": str(page.id),
            "slug": page.slug,
            "epistemic_status": "debunked",
            "state_key": state_key,
            "retired_reason": page.retired_reason,
        }


def is_debunked_for_state_key(
    context: KnowledgeRequestContext,
    *,
    state_key: str,
) -> bool:
    """Return True if a cautionary debunked tombstone exists for ``state_key``."""

    if not state_key:
        return False
    alias = current_tenant_db_alias()
    for page in (
        BrainPage.objects.using(alias)
        .for_organization(context.organization_id)
        .filter(status=BrainPage.Status.OPEN)
    ):
        facets = page.facets if isinstance(page.facets, Mapping) else {}
        if (
            facets.get("epistemic_status") == "debunked"
            and str(facets.get("state_key") or "") == state_key
        ):
            return True
    return False


def grade_epistemic_status_with_jev(
    context: KnowledgeRequestContext,
    page: BrainPage,
    *,
    peer_pages: Sequence[BrainPage] = (),
    client: JudgmentClient | None = None,
) -> dict[str, Any]:
    """Use Jev System One to adjudicate whether a page is verified, supported, learning, or contested."""

    _validate_context(context, write=True)
    active_client = client or CLIENT
    claims_count = (
        BrainClaim.objects.for_organization(context.organization_id)
        .filter(page=page, status=BrainClaim.Status.ACCEPTED)
        .count()
    )
    state: dict[str, Any] = {
        "job": "brain_epistemic_grade",
        "subject": {
            "slug": page.slug,
            "title": page.title,
            "page_type": page.page_type,
            "body": _clip_clean(page.body, 800),
            "source_refs_count": len(page.source_refs or []),
            "claims_count": claims_count,
            "last_verified": page.last_verified.isoformat() if page.last_verified else None,
        },
        "peers": [
            {
                "id": f"p{idx}",
                "slug": peer.slug,
                "title": peer.title,
                "body": _clip_clean(peer.body, 500),
            }
            for idx, peer in enumerate(peer_pages[:6])
        ],
    }
    questions: dict[str, NoulQuestion | ChoiceQuestion] = {
        "grounded": NoulQuestion(
            instructions="Is the subject page in the state backed by concrete, specific evidence rather than a provisional assumption?"
        ),
    }
    if state["peers"]:
        questions["relation"] = ChoiceQuestion(
            instructions="How do the peer pages in the state relate to the subject page's claims?",
            criteria={
                "corroborates": "Peers agree with and reinforce the subject page.",
                "contradicts": "At least one peer contradicts a specific claim on the subject page.",
                "independent": "Peers cover separate aspects with no contradiction.",
            },
        )

    decision = active_client.decide_with_status(
        organization_id=str(context.organization_id),
        state=state,
        questions=questions,
    )
    relation_choice = "independent"
    grounded_prob = 0.5
    if decision.ok and decision.response is not None:
        g_ans = decision.response.answers.get("grounded")
        if isinstance(g_ans, NoulAnswer):
            grounded_prob = float(g_ans.noul)
        r_ans = decision.response.answers.get("relation")
        if isinstance(r_ans, ChoiceAnswer):
            relation_choice = str(r_ans.choice)

    if relation_choice == "contradicts":
        status: EpistemicStatus = "contested"
    elif page.last_verified is not None or (grounded_prob >= 0.80 and (page.source_refs or claims_count > 0)):
        status = "verified"
    elif relation_choice == "corroborates" or grounded_prob >= 0.60:
        status = "supported"
    else:
        status = "learning"

    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        facets = dict(page.facets) if isinstance(page.facets, Mapping) else {}
        facets["epistemic_status"] = status
        facets["jev_grounded_prob"] = round(grounded_prob, 3)
        facets["jev_peer_relation"] = relation_choice
        page.facets = facets
        page.save(update_fields=["facets", "updated_at"])

    return {
        "slug": page.slug,
        "epistemic_status": status,
        "agent_rule": EPISTEMIC_AGENT_RULES[status],
        "grounded_prob": round(grounded_prob, 3),
        "peer_relation": relation_choice,
        "jev_status": decision.status,
    }


def curate_context_exhaust_with_jev(
    context: KnowledgeRequestContext,
    *,
    question: str,
    agent_answer: str,
    used_slugs: Sequence[str] = (),
    winning_resource: str | None = None,
    unguided_hypothesis: str | None = None,
    target_page_type: str = "decision",
    client: JudgmentClient | None = None,
) -> dict[str, Any]:
    """Curate agent 'context exhaust' using Jev System One:
    1. Screens whether the agent made an unguided assumption -> saves a 'learning' BrainPage unit.
    2. Screens whether the turn succeeded -> records a discovery shortcut route + updates EMA weights.
    """

    _validate_context(context, write=True)
    active_client = client or CLIENT
    state = {
        "job": "brain_context_exhaust_curate",
        "question": _clip_clean(question, 400),
        "agent_answer": _clip_clean(agent_answer, 800),
        "used_slugs": list(used_slugs)[:8],
        "winning_resource": str(winning_resource or ""),
        "unguided_hypothesis": _clip_clean(unguided_hypothesis or "", 400),
    }
    questions: dict[str, NoulQuestion] = {
        "unguided_assumption": NoulQuestion(
            instructions=(
                "Did the agent have to make an unguided domain assumption or judgment call "
                "because the existing knowledge base lacked explicit guidance?"
            )
        ),
        "endorsed_outcome": NoulQuestion(
            instructions=(
                "Did the agent resolve the question with a concrete, reusable finding or route?"
            )
        ),
    }
    decision = active_client.decide_with_status(
        organization_id=str(context.organization_id),
        state=state,
        questions=questions,
    )
    assumption_prob = 0.85 if unguided_hypothesis else 0.0
    endorsed_prob = 0.85 if winning_resource else 0.5
    if decision.ok and decision.response is not None:
        a_ans = decision.response.answers.get("unguided_assumption")
        if isinstance(a_ans, NoulAnswer):
            assumption_prob = float(a_ans.noul)
        e_ans = decision.response.answers.get("endorsed_outcome")
        if isinstance(e_ans, NoulAnswer):
            endorsed_prob = float(e_ans.noul)

    alias = current_tenant_db_alias()
    created_learning_slug: str | None = None
    recorded_shortcut_slug: str | None = None

    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)

        # 1. Record discovery shortcut route on the primary used page
        if winning_resource and used_slugs and endorsed_prob >= 0.60:
            primary_slug = str(used_slugs[0]).strip()
            target_page = (
                BrainPage.objects.using(alias)
                .for_organization(context.organization_id)
                .select_for_update()
                .filter(slug=primary_slug, status=BrainPage.Status.ACCEPTED)
                .first()
            )
            if target_page is not None:
                facets = dict(target_page.facets) if isinstance(target_page.facets, Mapping) else {}
                routes = list(facets.get("shortcut_routes") or [])
                routes.append(
                    {
                        "question_pattern": _clip_clean(question, 200),
                        "winning_resource": str(winning_resource).strip(),
                        "recorded_at": timezone.now().isoformat(),
                    }
                )
                facets["shortcut_routes"] = routes[-10:]
                target_page.facets = facets
                target_page.save(update_fields=["facets", "updated_at"])
                recorded_shortcut_slug = target_page.slug

        # 2. Mint a 'learning' unit when the agent had to make an unguided assumption
        if unguided_hypothesis and assumption_prob >= 0.70:
            slug_base = "learning-" + _slugify_token(question).replace("_", "-")[:40]
            candidate_state_key = f"domain:{slug_base.replace('-', '_')}:learning"
            if not is_debunked_for_state_key(context, state_key=candidate_state_key):
                existing = (
                    BrainPage.objects.using(alias)
                    .for_organization(context.organization_id)
                    .filter(slug=slug_base)
                    .first()
                )
                if existing is None:
                    now = timezone.now()
                    learning_page = BrainPage.objects.using(alias).create(
                        organization_id=context.organization_id,
                        page_type=target_page_type if target_page_type in PAGE_CATALOG else "decision",
                        title=question.strip() if question.strip().endswith("?") else f"{question.strip()}?",
                        slug=slug_base,
                        body=str(unguided_hypothesis).strip(),
                        status=BrainPage.Status.ACCEPTED,
                        as_of=now,
                        author_kind=BrainPage.AuthorKind.AGENT,
                        author_ref="agent:context-exhaust-curator",
                        confidence="agent-inferred",
                        visibility="org",
                        facets={
                            "epistemic_status": "learning",
                            "canonical_question": (
                                question.strip() if question.strip().endswith("?") else f"{question.strip()}?"
                            ),
                            "state_key": candidate_state_key,
                            "purpose": "domain_interpretation",
                            "importance_weight": DEFAULT_IMPORTANCE_WEIGHT,
                        },
                    )
                    created_learning_slug = learning_page.slug

    weight_result = {"updated_slugs": [], "weights": {}, "multipliers": {}}
    if used_slugs:
        weight_result = update_unit_importance_weights(
            context,
            used_slugs=used_slugs,
            rating_score=endorsed_prob,
            implicit=True,
        )

    return {
        "created_learning_slug": created_learning_slug,
        "recorded_shortcut_slug": recorded_shortcut_slug,
        "assumption_prob": round(assumption_prob, 3),
        "endorsed_prob": round(endorsed_prob, 3),
        "weight_updates": weight_result,
    }


def _visible_accepted_native_pages(
    context: KnowledgeRequestContext, *, always_on_only: bool = False
) -> list[BrainPage]:
    from users.models import Organization

    alias = current_tenant_db_alias()
    organization = Organization.objects.filter(id=context.organization_id).first()
    if organization is None:
        return []
    reader = reader_identity(context)
    qs = (
        BrainPage.objects.using(alias)
        .for_organization(context.organization_id)
        .filter(status=BrainPage.Status.ACCEPTED)
    )
    if always_on_only:
        qs = qs.filter(always_on=True)
    rows = list(qs.order_by("-always_on", "page_type", "slug"))
    visible: list[BrainPage] = []
    for page in rows:
        facets = page.facets if isinstance(page.facets, Mapping) else {}
        if facets.get("epistemic_status") == "debunked":
            continue
        if page_is_visible(page, reader, organization=organization)[0]:
            visible.append(page)
    return visible


def extract_temporal_window(question: str) -> tuple[date, date] | None:
    """Extract an explicit (start_date, end_date) window from a temporal query."""

    m = _TEMPORAL_QUERY_RE.search(str(question or ""))
    if not m:
        return None
    if m.group(1) and m.group(2):
        year = int(m.group(1))
        month = int(m.group(2))
        if m.group(3):
            day = min(28, max(1, int(m.group(3))))
            d = date(year, month, day)
            return d, date(year, 12, 31)
        start = date(year, month, 1)
        end = date(year, month, 28)
        return start, end
    if m.group(4) and m.group(5):
        month = _MONTH_NUM[m.group(4).lower()]
        year = int(m.group(5))
        return date(year, month, 1), date(year, month, 28)
    if m.group(6):
        year = int(m.group(6))
        return date(year, 1, 1), date(year, 12, 31)
    return None


def classify_query_route(
    context: KnowledgeRequestContext,
    question: str,
    *,
    client: JudgmentClient | None = None,
    use_jev_for_ambiguous: bool = False,
) -> QueryRouteKind:
    """Deterministic + optional Jev Choice query router across the 4 Brain retrieval strategies."""

    q = str(question or "").strip()
    if _CONTESTED_QUERY_RE.search(q):
        return "contested_audit"
    if _BROAD_QUERY_RE.search(q):
        return "broad_aggregation"
    if extract_temporal_window(q) is not None:
        return "temporal_window"
    if use_jev_for_ambiguous and client is not None:
        decision = client.decide_with_status(
            organization_id=str(context.organization_id),
            state={"job": "brain_query_route", "question": _clip_clean(q, 300)},
            questions={
                "route": ChoiceQuestion(
                    instructions="Which retrieval strategy best answers the question in the state?",
                    criteria={
                        "fact_lookup": "Specific fact, rule, persona, competitor, or playbook question.",
                        "broad_aggregation": "Count, total, or inventory breakdown across the whole Brain.",
                        "temporal_window": "Question scoped to a specific date, month, or year.",
                        "contested_audit": "Question asking where sources disagree or which rules are contested.",
                    },
                )
            },
        )
        if decision.ok and decision.response is not None:
            ans = decision.response.answers.get("route")
            if isinstance(ans, ChoiceAnswer) and ans.choice in (
                "fact_lookup",
                "broad_aggregation",
                "temporal_window",
                "contested_audit",
            ):
                return ans.choice  # type: ignore[return-value]
    return "fact_lookup"


def build_broad_catalog_summary(
    context: KnowledgeRequestContext,
    *,
    pages: Sequence[BrainPage] | None = None,
) -> dict[str, Any]:
    """Execute a BROAD catalog aggregation over visible accepted BrainPages."""

    visible = list(pages) if pages is not None else _visible_accepted_native_pages(context)
    conflicts_by_slug = collect_inline_conflicts_for_pages(context, visible)
    by_type: Counter[str] = Counter()
    by_status: Counter[str] = Counter()
    by_purpose: Counter[str] = Counter()
    always_on_slugs: list[str] = []
    contested_slugs: list[str] = []
    learning_slugs: list[str] = []

    for page in visible:
        by_type[page.page_type] += 1
        has_conf = bool(conflicts_by_slug.get(page.slug))
        ep_status = derive_epistemic_status(page, has_conflicts=has_conf)
        by_status[ep_status] += 1
        by_purpose[resolve_purpose(page)] += 1
        if page.always_on:
            always_on_slugs.append(page.slug)
        if ep_status == "contested":
            contested_slugs.append(page.slug)
        elif ep_status == "learning":
            learning_slugs.append(page.slug)

    return {
        "total_accepted_pages": len(visible),
        "counts_by_page_type": dict(sorted(by_type.items())),
        "counts_by_epistemic_status": dict(sorted(by_status.items())),
        "counts_by_purpose": dict(sorted(by_purpose.items())),
        "always_on_count": len(always_on_slugs),
        "always_on_slugs": sorted(always_on_slugs),
        "contested_slugs": sorted(contested_slugs),
        "learning_slugs": sorted(learning_slugs),
    }


__all__ = [
    "DEFAULT_FEEDBACK_ALPHA",
    "DEFAULT_IMPORTANCE_WEIGHT",
    "EPISTEMIC_AGENT_RULES",
    "EPISTEMIC_STATUS_VALUES",
    "SPARKLINE_DAYS",
    "BrainKnowledgeUnit",
    "EpistemicStatus",
    "KnowledgePurpose",
    "QueryRouteKind",
    "build_broad_catalog_summary",
    "build_canonical_question",
    "build_state_key",
    "classify_query_route",
    "collect_connected_facts_for_pages",
    "collect_inline_conflicts_for_pages",
    "compile_page_knowledge_units",
    "compute_retrieval_popularity_30d",
    "curate_context_exhaust_with_jev",
    "derive_epistemic_status",
    "extract_temporal_window",
    "grade_epistemic_status_with_jev",
    "importance_multiplier",
    "is_debunked_for_state_key",
    "mark_page_debunked",
    "matching_shortcut_route",
    "page_importance_weight",
    "record_page_retrieval_hit",
    "resolve_purpose",
    "select_best_unit_for_question",
    "update_unit_importance_weights",
]
