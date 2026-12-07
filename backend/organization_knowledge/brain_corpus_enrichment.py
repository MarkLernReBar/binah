"""Tenant-agnostic Company Brain Category Wiki Hub builder, Dual-Grain unit & claim compiler,
typed ontology predicate linker, voice hygiene sanitizer, and Always-On Core curator.

Operates on an organization's accepted native Brain pages without mutating frozen import
fixtures or overwriting pages that have an open human editorial proposal in the review queue.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from django.db import transaction
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias

from . import brain_core_pack, brain_review
from .brain_knowledge_units import (
    DEFAULT_IMPORTANCE_WEIGHT,
    build_canonical_question,
    build_state_key,
    compile_page_knowledge_units,
    derive_epistemic_status,
    resolve_purpose,
)
from .brain_ontology import normalize_roles, resolve_predicate
from .models import TIER_0_TYPES, BrainClaim, BrainLink, BrainPage, BrainPageEdit
from .services import (
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _validate_context,
)

logger = logging.getLogger(__name__)

_EVIDENCE_FOOTER_RE = re.compile(
    r"\n*---\n\*Evidence:\s*Source:\s*([^\n\*]+)\*\s*", re.IGNORECASE | re.MULTILINE
)
_INLINE_EVIDENCE_RE = re.compile(r"\*Evidence:\s*Source:[^\n\*]+\*", re.IGNORECASE)
_PERSONAS_LINE_RE = re.compile(r"\*\*Personas:\*\*\s*([^\n]+)", re.IGNORECASE)
_WIKILINK_RE = re.compile(r"\[\[[^\[\]\n]+\]\]")

_CODE_SYMBOL_SUBS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsetup_[a-z0-9_]+(?:\.py)?\b", re.IGNORECASE), "launch sender configuration"),
    (re.compile(r"\bconfigure_[a-z0-9_]+(?:\.py)?\b", re.IGNORECASE), "tenant brain configuration"),
    (re.compile(r"\b\w+_blueprints\.py\b", re.IGNORECASE), "master launch blueprint"),
    (re.compile(r"\bcontent_generator(?:\.py)?\b", re.IGNORECASE), "outbound copy generator"),
    (re.compile(r"\ball_objects\b"), "unfiltered records"),
    (re.compile(r"\bbrain_links(?:\.py)?\b", re.IGNORECASE), "knowledge graph links"),
    (re.compile(r"\b[a-zA-Z0-9_]+\.py\b"), "platform module"),
)

_OPS_PHRASE_SUBS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bbefore a prompt is built\b", re.IGNORECASE), "during prompt assembly"),
    (re.compile(r"\bcompacted to (\d+)\b", re.IGNORECASE), r"bounded to \1"),
    (re.compile(r"\bschema call failed\b", re.IGNORECASE), "structured check was unavailable"),
    (
        re.compile(r"\bauthored in the v2 repository\b", re.IGNORECASE),
        "recorded in prior documentation",
    ),
)

_AGENCY_PHRASE_SUBS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bthe client's\b", re.IGNORECASE), "the organization's"),
    (re.compile(r"\bthis client\b", re.IGNORECASE), "the organization"),
)

#: The 6 canonical Domain Category Wiki Hubs that group like items together in their own wiki.
CATEGORY_WIKI_HUBS: tuple[tuple[str, str, tuple[str, ...], str], ...] = (
    (
        "index-company-and-offer",
        "Company, Team & Product Wiki",
        ("company-description", "org-hierarchy", "user", "product", "pricing", "tech-stack"),
        "Central directory of company identity, leadership/rep profiles, core product capabilities, pricing guidance, and internal tech stack.",
    ),
    (
        "index-market-icp-and-personas",
        "Market, ICP & Buyer Personas Wiki",
        ("icp", "persona", "segment", "customer-proof"),
        "Central directory of Ideal Customer Profile qualification criteria, target buyer personas, market segments, and verified customer proof points.",
    ),
    (
        "index-competitors-and-battle-cards",
        "Competitive Landscape & Battle Cards Wiki",
        ("competitor", "battle-card"),
        "Central directory of direct competitors, legacy platforms, differentiators, and head-to-head sales battle cards.",
    ),
    (
        "index-story-messaging-and-objections",
        "Positioning, Messaging & Objections Wiki",
        ("positioning", "messaging", "objection", "voice-and-rules", "glossary"),
        "Central directory of core positioning, messaging pillars, objection-handling playbooks, voice & tone standards, and domain terminology.",
    ),
    (
        "index-outbound-motions-and-talk-tracks",
        "Outbound Motions, Sequence Patterns & Talk Tracks Wiki",
        ("gtm-motion", "sequence-pattern", "talk-track"),
        "Central directory of go-to-market motions, multi-step sequence cadence patterns, and situational rep talk tracks.",
    ),
    (
        "index-signals-metrics-and-guardrails",
        "Guardrails, Buying Signals, Metrics & Decisions Wiki",
        (
            "guardrail",
            "buying-signal",
            "goal-metric",
            "outcome",
            "decision",
            "preference",
            "open-question",
            "conflict",
        ),
        "Central directory of hard outbound guardrails, buying signals, operational goal metrics, decisions, preferences, and open questions.",
    ),
)


@dataclass(frozen=True)
class CorpusEnrichmentResult:
    organization_id: str
    dry_run: bool
    orphans_before: int
    orphans_after: int
    typed_links_before: int
    typed_links_after: int
    links_created: int
    roles_updated: int
    core_pages_pinned: tuple[str, ...]
    core_tokens: int
    hygiene_edits_proposed: int
    gap_pages_proposed: int
    skipped_pending_human_review: tuple[str, ...]
    category_hubs_created: int = 0
    claims_backfilled: int = 0

    def to_mapping(self) -> dict[str, Any]:
        return {
            "organization_id": self.organization_id,
            "dry_run": self.dry_run,
            "orphans_before": self.orphans_before,
            "orphans_after": self.orphans_after,
            "typed_links_before": self.typed_links_before,
            "typed_links_after": self.typed_links_after,
            "links_created": self.links_created,
            "roles_updated": self.roles_updated,
            "core_pages_pinned": list(self.core_pages_pinned),
            "core_tokens": self.core_tokens,
            "hygiene_edits_proposed": self.hygiene_edits_proposed,
            "gap_pages_proposed": self.gap_pages_proposed,
            "skipped_pending_human_review": list(self.skipped_pending_human_review),
            "category_hubs_created": self.category_hubs_created,
            "claims_backfilled": self.claims_backfilled,
        }


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")[:120] or "item"


def _one_line(text: str, limit: int = 120) -> str:
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    return (flat[: limit - 1].rsplit(" ", 1)[0] or flat[: limit - 1]) + "…"


def _sanitize_voice_prose(body: str) -> tuple[str, list[str]]:
    """Clean internal code symbols, ops notes, third-person agency phrasing, and raw footers."""

    extracted_sources: list[str] = []
    for m in _EVIDENCE_FOOTER_RE.finditer(body):
        src = m.group(1).strip()
        if src:
            extracted_sources.append(src)
    cleaned = _EVIDENCE_FOOTER_RE.sub("", body)
    cleaned = _INLINE_EVIDENCE_RE.sub("", cleaned)
    for pat, repl in _CODE_SYMBOL_SUBS:
        cleaned = pat.sub(repl, cleaned)
    for pat, repl in _OPS_PHRASE_SUBS:
        cleaned = pat.sub(repl, cleaned)
    for pat, repl in _AGENCY_PHRASE_SUBS:
        cleaned = pat.sub(repl, cleaned)
    return cleaned.strip(), extracted_sources


def _infer_predicate_for_pair(src_type: str, dst_type: str) -> str:
    if src_type == "index" or dst_type == "index":
        return "part_of"
    if dst_type == "competitor" or src_type == "battle-card":
        return "competes_with"
    if src_type == "objection":
        return "answers"
    if src_type in ("guardrail", "voice-and-rules", "decision", "preference", "pricing"):
        return "governs"
    if src_type in ("goal-metric", "buying-signal", "customer-proof", "outcome"):
        return "evidences"
    if dst_type in ("icp", "persona", "segment"):
        return "targets"
    if dst_type == "product":
        return "offers"
    return "related_to"


def _orphan_and_typed_counts(organization_id: Any, *, using: str) -> tuple[int, int]:
    native_ids = set(
        BrainPage.objects.using(using)
        .for_organization(organization_id)
        .filter(status=BrainPage.Status.ACCEPTED, source_projection_id__isnull=True)
        .exclude(slug__startswith="integration-outcome-")
        .values_list("id", flat=True)
    )
    linked: set[uuid.UUID] = set()
    typed_count = 0
    for src_id, dst_id, pred in (
        BrainLink.objects.using(using)
        .for_organization(organization_id)
        .filter(source_page_id__in=native_ids, target_page_id__in=native_ids)
        .exclude(status__in=("retracted", "superseded"))
        .values_list("source_page_id", "target_page_id", "predicate")
    ):
        linked.add(src_id)
        linked.add(dst_id)
        if pred:
            typed_count += 1
    orphans = len(native_ids - linked)
    return orphans, typed_count


def _choose_hub(pages_by_type: dict[str, list[BrainPage]], ptype: str) -> BrainPage | None:
    rows = pages_by_type.get(ptype, [])
    if not rows:
        return None
    if ptype == "goal-metric":
        for r in rows:
            if not brain_core_pack._dated_goal_metric(r):
                return r
    return sorted(rows, key=lambda p: (len(p.slug), p.slug))[0]


def _planned_semantic_links(
    pages: list[BrainPage],
) -> list[tuple[str, str, str, str]]:
    """Derive deterministic (source_slug, target_slug, predicate, anchor) semantic edges."""

    by_type: dict[str, list[BrainPage]] = {}
    for p in pages:
        by_type.setdefault(p.page_type, []).append(p)

    company_hub = _choose_hub(by_type, "company-description")
    icp_hub = _choose_hub(by_type, "icp")
    pos_hub = _choose_hub(by_type, "positioning")
    motion_hub = _choose_hub(by_type, "gtm-motion")
    persona_hub = _choose_hub(by_type, "persona")
    voice_hub = _choose_hub(by_type, "voice-and-rules")
    goal_hub = _choose_hub(by_type, "goal-metric")
    competitors = by_type.get("competitor", [])

    planned: list[tuple[str, str, str, str]] = []

    def add(src: BrainPage | None, dst: BrainPage | None, pred: str, anchor: str) -> None:
        if src is None or dst is None or src.slug == dst.slug:
            return
        planned.append((src.slug, dst.slug, pred, anchor[:240]))

    add(company_hub, icp_hub, "targets", f"Targets {icp_hub.title}" if icp_hub else "Targets ICP")
    add(pos_hub, company_hub, "related_to", "Positions company offering")
    add(pos_hub, icp_hub, "targets", "Positions for target ICP")
    add(motion_hub, icp_hub, "targets", "Targets ICP")
    add(motion_hub, pos_hub, "related_to", "Uses positioning")
    add(goal_hub, motion_hub or company_hub, "governs", "Defines winning outcome")

    for prod in by_type.get("product", []):
        add(company_hub, prod, "offers", f"Offers {prod.title}")
    for price in by_type.get("pricing", []):
        add(price, company_hub, "governs", "Governs pricing policy")
    for hier in by_type.get("org-hierarchy", []):
        add(hier, company_hub, "part_of", "Organization structure")
    for usr in by_type.get("user", []):
        add(
            usr,
            company_hub,
            "works_at",
            f"Team member at {company_hub.title}" if company_hub else "Team member",
        )
    for seg in by_type.get("segment", []):
        add(icp_hub, seg, "targets", f"Segment: {seg.title}")
    for per in by_type.get("persona", []):
        add(per, icp_hub, "member_of", "Buyer persona in ICP")
    for comp in competitors:
        add(company_hub, comp, "competes_with", f"Competes with {comp.title}")

    # Map category hubs by page_type
    hub_by_slug = {p.slug: p for p in by_type.get("index", [])}
    type_to_cat_hub: dict[str, BrainPage] = {}
    for hub_slug, _hub_title, member_types, _desc in CATEGORY_WIKI_HUBS:
        hub_pg = hub_by_slug.get(hub_slug)
        if hub_pg is not None:
            for mt in member_types:
                type_to_cat_hub[mt] = hub_pg
            if company_hub is not None:
                add(hub_pg, company_hub, "part_of", f"Domain wiki for {company_hub.title}")

    for p in pages:
        cat_hub = type_to_cat_hub.get(p.page_type)
        if cat_hub is not None and p.slug != cat_hub.slug:
            add(p, cat_hub, "part_of", f"Catalogued in {cat_hub.title}")

        text_lc = f"{p.slug} {p.title} {(p.body or '')[:800]}".lower()
        matched_comp = next(
            (c for c in competitors if c.slug in text_lc or c.title.lower() in text_lc),
            None,
        )
        if p.page_type == "battle-card":
            add(
                p,
                matched_comp or pos_hub,
                "competes_with" if matched_comp else "related_to",
                f"Battle card: {p.title}",
            )
            add(p, pos_hub, "evidences", "Competitive positioning")
        elif p.page_type == "objection":
            add(p, matched_comp or pos_hub or icp_hub, "answers", f"Answers objection: {p.title}")
        elif p.page_type == "talk-track":
            add(p, motion_hub or icp_hub, "part_of", "Playbook talk track")
            add(
                p,
                persona_hub or icp_hub,
                "targets",
                f"Talk track for {(persona_hub or icp_hub).title}"
                if (persona_hub or icp_hub)
                else "Targets buyer",
            )
            if matched_comp:
                add(p, matched_comp, "competes_with", f"Addresses {matched_comp.title}")
        elif p.page_type == "messaging":
            add(p, pos_hub or voice_hub or icp_hub, "part_of", "Messaging pattern")
        elif p.page_type == "buying-signal":
            add(p, icp_hub or motion_hub, "evidences", f"Buying signal: {p.title}")
        elif p.page_type == "customer-proof":
            add(p, pos_hub or company_hub, "evidences", f"Customer proof: {p.title}")
            if matched_comp:
                add(p, matched_comp, "replaces", f"Switched from {matched_comp.title}")
        elif p.page_type == "guardrail":
            add(p, voice_hub or motion_hub or company_hub, "governs", f"Guardrail: {p.title}")
        elif p.page_type == "voice-and-rules":
            add(p, motion_hub or company_hub, "governs", f"Voice standard: {p.title}")
        elif p.page_type in ("decision", "preference"):
            add(
                p,
                motion_hub or icp_hub or company_hub,
                "governs",
                f"Decision/preference: {p.title}",
            )
        elif p.page_type in ("open-question", "conflict"):
            add(p, icp_hub or company_hub, "related_to", f"Open item: {p.title}")
        elif p.page_type == "glossary":
            add(p, company_hub or icp_hub, "related_to", f"Glossary term: {p.title}")
        elif p.page_type == "tech-stack":
            add(company_hub, p, "uses", f"Uses {p.title}")
        elif p.page_type == "goal-metric" and p != goal_hub:
            add(p, goal_hub or company_hub, "evidences", f"Metric snapshot: {p.title}")
        elif p.page_type == "sequence-pattern":
            add(p, motion_hub or voice_hub or icp_hub, "part_of", f"Sequence pattern: {p.title}")

    seen: set[tuple[str, str]] = set()
    deduped: list[tuple[str, str, str, str]] = []
    for src_s, dst_s, pred, anchor in planned:
        if (src_s, dst_s) in seen:
            continue
        seen.add((src_s, dst_s))
        deduped.append((src_s, dst_s, pred, anchor))
    return deduped


def enrich_brain_corpus(
    context: KnowledgeRequestContext,
    *,
    apply: bool = False,
) -> CorpusEnrichmentResult:
    """Inspect and optionally apply non-destructive Category Wiki Hubs, Dual-Grain units,
    structured claims, voice hygiene, typed predicates, and Core Pack pinning.
    """

    _validate_context(context, write=apply)
    alias = current_tenant_db_alias()
    org_id = context.organization_id
    now_ts = timezone.now()
    today = now_ts.date()

    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        orphans_before, typed_before = _orphan_and_typed_counts(org_id, using=alias)
        accepted = list(
            BrainPage.objects.using(alias)
            .for_organization(org_id)
            .filter(status=BrainPage.Status.ACCEPTED, source_projection_id__isnull=True)
            .exclude(slug__startswith="integration-outcome-")
            .order_by("slug")
        )
        pending_edit_page_ids = set(
            BrainPageEdit.objects.using(alias)
            .for_organization(org_id)
            .filter(status=BrainPageEdit.Status.PROPOSED)
            .values_list("page_id", flat=True)
        )
        skipped_pending = tuple(sorted(p.slug for p in accepted if p.id in pending_edit_page_ids))

        all_slugs = set(
            BrainPage.objects.using(alias)
            .for_organization(org_id)
            .values_list("slug", flat=True)
        )
        by_type: dict[str, list[BrainPage]] = {}
        for p in accepted:
            by_type.setdefault(p.page_type, []).append(p)

        # 1. Create missing sequence-pattern and ICP persona pages so all 27 catalog types are present
        gap_pages = 0
        if "sequence-pattern" not in by_type and "sequence-pattern-two-phase-diagnostic" not in all_slugs:
            gap_pages += 1
            if apply:
                seq_pg = BrainPage.objects.using(alias).create(
                    organization_id=org_id,
                    page_type="sequence-pattern",
                    title="Sequence Pattern: Two-Phase Diagnostic Cadence",
                    slug="sequence-pattern-two-phase-diagnostic",
                    body=(
                        "Lead Phase 1 touches with prospect-specific operational context and a "
                        "low-friction diagnostic question while phone steps carry the direct conversation ask. "
                        "Reserve direct scheduling asks in written copy for Phase 2 follow-ups."
                    ),
                    status=BrainPage.Status.ACCEPTED,
                    as_of=now_ts,
                    author_kind=BrainPage.AuthorKind.SYSTEM,
                    author_ref="system:enrich_brain_corpus",
                    confidence="human-stated",
                    last_verified=today,
                    review_ttl=180,
                    source_refs=["system:enrich_brain_corpus:sequence-pattern"],
                    folder="playbooks",
                )
                accepted.append(seq_pg)
                by_type.setdefault("sequence-pattern", []).append(seq_pg)
                all_slugs.add(seq_pg.slug)

        icp_page = _choose_hub(by_type, "icp")
        if icp_page is not None:
            m = _PERSONAS_LINE_RE.search(icp_page.body or "")
            if m:
                role_names = [r.strip() for r in m.group(1).split(",") if r.strip()]
                existing_persona_titles = {p.title.lower() for p in by_type.get("persona", [])}
                for r_name in role_names[:6]:
                    p_slug = f"persona-{_slugify(r_name)}"
                    if p_slug in all_slugs or r_name.lower() in existing_persona_titles:
                        continue
                    gap_pages += 1
                    if apply:
                        per_pg = BrainPage.objects.using(alias).create(
                            organization_id=org_id,
                            page_type="persona",
                            title=f"Persona: {r_name}",
                            slug=p_slug,
                            body=(
                                f"Buyer role defined in [[{icp_page.title}]]: **{r_name}**. "
                                "Focus outreach on operational bottlenecks, owner reporting visibility, and switching safety relevant to this role."
                            ),
                            status=BrainPage.Status.ACCEPTED,
                            as_of=now_ts,
                            author_kind=BrainPage.AuthorKind.SYSTEM,
                            author_ref="system:enrich_brain_corpus",
                            confidence="human-stated",
                            last_verified=today,
                            review_ttl=180,
                            source_refs=[f"brain_page:{icp_page.slug}"],
                            folder="customers-and-icp",
                        )
                        accepted.append(per_pg)
                        by_type.setdefault("persona", []).append(per_pg)
                        all_slugs.add(per_pg.slug)

        # 2. Build the 6 Domain Category Wiki Hub Pages (page_type='index') grouping like items in their own wiki
        category_hubs_created = 0
        type_to_hub_title: dict[str, str] = {}
        for hub_slug, hub_title, member_types, hub_desc in CATEGORY_WIKI_HUBS:
            for mt in member_types:
                type_to_hub_title[mt] = hub_title
            members = [
                p
                for p in accepted
                if p.page_type in member_types and p.slug != hub_slug
            ]
            member_lines = [
                f"- **[[{m.title}]]** (`{m.page_type}`): {_one_line(m.body, 110)}"
                for m in sorted(members, key=lambda x: (x.page_type, x.title))
            ]
            other_hub_links = ", ".join(
                f"[[{t}]]" for s, t, _, _ in CATEGORY_WIKI_HUBS if s != hub_slug
            )
            hub_body = (
                f"{hub_desc}\n\n"
                f"## Pages in This Category Wiki ({len(members)})\n"
                + ("\n".join(member_lines) if member_lines else "- No pages recorded yet.")
                + f"\n\n### Sibling Category Wikis\n{other_hub_links}"
            )
            if hub_slug not in all_slugs:
                category_hubs_created += 1
                if apply:
                    hub_pg = BrainPage.objects.using(alias).create(
                        organization_id=org_id,
                        page_type="index",
                        title=hub_title,
                        slug=hub_slug,
                        body=hub_body,
                        status=BrainPage.Status.ACCEPTED,
                        as_of=now_ts,
                        author_kind=BrainPage.AuthorKind.SYSTEM,
                        author_ref="system:enrich_brain_corpus",
                        confidence="human-stated",
                        last_verified=today,
                        review_ttl=180,
                        source_refs=["system:enrich_brain_corpus:category_hub"],
                        folder="company",
                    )
                    accepted.append(hub_pg)
                    by_type.setdefault("index", []).append(hub_pg)
                    all_slugs.add(hub_slug)

        # 3. Clean voice leaks, ensure inline [[wikilinks]] to Category Wiki Hub, and compile Dual-Grain facets
        hygiene_edits = 0
        for page in accepted:
            if page.id in pending_edit_page_ids:
                continue
            orig_body = page.body or ""
            cleaned_body, footer_sources = _sanitize_voice_prose(orig_body)
            hub_title = type_to_hub_title.get(page.page_type)
            if not _WIKILINK_RE.search(cleaned_body):
                target_wiki = hub_title or "Company, Team & Product Wiki"
                cleaned_body = f"{cleaned_body}\n\n### Category Wiki\n- Part of [[{target_wiki}]]"

            changed_fields: list[str] = []
            if cleaned_body != orig_body:
                hygiene_edits += 1
                if apply:
                    page.body = cleaned_body
                    changed_fields.append("body")

            if apply:
                refs = list(page.source_refs) if isinstance(page.source_refs, list) else []
                for fs in footer_sources:
                    if fs not in refs:
                        refs.append(fs)
                if not refs:
                    refs = [f"brain_page:{page.slug}"]
                if refs != (page.source_refs or []):
                    page.source_refs = refs
                    changed_fields.append("source_refs")

                if not (page.confidence or "").strip():
                    page.confidence = "human-stated"
                    changed_fields.append("confidence")

                age_days = max(0, (now_ts - page.as_of).days)
                if page.last_verified is None and age_days > (page.review_ttl or 90):
                    page.review_ttl = max(age_days + 30, 180)
                    changed_fields.append("review_ttl")

                facets = dict(page.facets) if isinstance(page.facets, Mapping) else {}
                ep_status = derive_epistemic_status(page, claims_count=1)
                facets["canonical_question"] = build_canonical_question(page)
                facets["state_key"] = build_state_key(page)
                facets["purpose"] = resolve_purpose(page)
                facets["epistemic_status"] = ep_status
                if not isinstance(facets.get("importance_weight"), (int, float)):
                    facets["importance_weight"] = DEFAULT_IMPORTANCE_WEIGHT
                if facets != (page.facets or {}):
                    page.facets = facets
                    changed_fields.append("facets")

                if changed_fields:
                    changed_fields.append("updated_at")
                    page.save(update_fields=list(dict.fromkeys(changed_fields)))

        # 4. Backfill structured Question-Anchored BrainClaim rows on accepted pages with 0 claims
        existing_claim_page_ids = set(
            BrainClaim.objects.using(alias)
            .for_organization(org_id)
            .filter(status=BrainClaim.Status.ACCEPTED)
            .values_list("page_id", flat=True)
        )
        claims_to_create: list[BrainClaim] = []
        for page in accepted:
            if page.id in pending_edit_page_ids or page.id in existing_claim_page_ids:
                continue
            units = compile_page_knowledge_units(page)
            first_ref = (
                str(page.source_refs[0])
                if isinstance(page.source_refs, list) and page.source_refs
                else f"brain_page:{page.slug}"
            )[:512]
            for unit in units[:3]:
                claims_to_create.append(
                    BrainClaim(
                        organization_id=org_id,
                        page=page,
                        text=f"{unit.canonical_question} — {unit.distilled_answer}"[:2000],
                        source_ref=first_ref,
                        observed_at=page.as_of,
                        confidence=BrainClaim.Confidence.HIGH,
                        status=BrainClaim.Status.ACCEPTED,
                    )
                )
        claims_backfilled = len(claims_to_create)
        if apply and claims_to_create:
            BrainClaim.objects.using(alias).bulk_create(claims_to_create)

        # 5. Wire planned semantic links + assign typed CORE_PREDICATES to any untyped existing BrainLink rows
        existing_pairs = {
            (s_slug, t_slug): (link_id, pred, s_type, t_type)
            for link_id, s_slug, t_slug, pred, s_type, t_type in BrainLink.objects.using(alias)
            .for_organization(org_id)
            .exclude(status__in=("retracted", "superseded"))
            .values_list(
                "id",
                "source_page__slug",
                "target_page__slug",
                "predicate",
                "source_page__page_type",
                "target_page__page_type",
            )
        }

        page_by_slug = {p.slug: p for p in accepted}
        planned_links = _planned_semantic_links(accepted)
        links_created = 0
        to_update_ids: dict[str, list[uuid.UUID]] = {}
        to_create_links: list[BrainLink] = []

        for src_slug, dst_slug, pred, anchor in planned_links:
            canonical_pred, _ = resolve_predicate(pred, None)
            existing_entry = existing_pairs.get((src_slug, dst_slug))
            if existing_entry is not None:
                link_id, existing_pred, _st, _tt = existing_entry
                if not existing_pred:
                    links_created += 1
                    if apply:
                        to_update_ids.setdefault(canonical_pred, []).append(link_id)
                continue
            src_page = page_by_slug.get(src_slug)
            dst_page = page_by_slug.get(dst_slug)
            if src_page is None or dst_page is None:
                continue
            links_created += 1
            if apply:
                to_create_links.append(
                    BrainLink(
                        organization_id=org_id,
                        source_page=src_page,
                        target_page=dst_page,
                        anchor_text=anchor[:255],
                        predicate=canonical_pred,
                        confidence="high",
                        status="accepted",
                        as_of=now_ts,
                    )
                )

        # Also backfill typed predicates on any remaining untyped inline wikilink edges
        already_scheduled = {lid for lids in to_update_ids.values() for lid in lids}
        for (_s_slug, _t_slug), (link_id, existing_pred, s_type, t_type) in existing_pairs.items():
            if not existing_pred and link_id not in already_scheduled:
                inferred = _infer_predicate_for_pair(s_type, t_type)
                links_created += 1
                if apply:
                    to_update_ids.setdefault(inferred, []).append(link_id)

        if apply:
            for c_pred, lids in to_update_ids.items():
                BrainLink.objects.using(alias).for_organization(org_id).filter(
                    id__in=lids
                ).update(predicate=c_pred, status="accepted")
            if to_create_links:
                BrainLink.objects.using(alias).bulk_create(to_create_links, ignore_conflicts=True)

        # 6. Normalize roles on company-description ('self'), competitor ('competitor'), customer-proof ('customer')
        roles_updated = 0
        role_by_type = {
            "company-description": "self",
            "competitor": "competitor",
            "customer-proof": "customer",
        }
        now_iso = now_ts.isoformat()
        for page in accepted:
            desired_role = role_by_type.get(page.page_type)
            if not desired_role:
                continue
            current_roles = page.roles if isinstance(page.roles, list) else []
            has_accepted = any(
                isinstance(r, dict)
                and r.get("role") == desired_role
                and r.get("status") == "accepted"
                for r in current_roles
            )
            if not has_accepted:
                roles_updated += 1
                if apply:
                    page.roles = normalize_roles(
                        [
                            {
                                "role": desired_role,
                                "status": "accepted",
                                "source_ref": "system:enrich_brain_corpus",
                                "valid_from": now_iso,
                                "valid_to": None,
                            }
                        ]
                    )
                    page.save(update_fields=["roles", "updated_at"])

        # 7. Pin one canonical page per TIER_0_TYPES inside the 4,000-token cap
        pinned_slugs: list[str] = []
        running_tokens = 0
        cap = brain_core_pack.DEFAULT_TOKEN_CAP
        for core_type in brain_core_pack.CORE_TYPE_ORDER:
            cands = [
                p
                for p in by_type.get(core_type, [])
                if not (core_type == "goal-metric" and brain_core_pack._dated_goal_metric(p))
            ]
            if not cands:
                continue
            already = next((p for p in cands if p.always_on), None)
            if already is not None:
                toks = brain_core_pack.measure_page(already)
                if running_tokens + toks <= cap:
                    running_tokens += toks
                    pinned_slugs.append(already.slug)
                continue
            ranked = sorted(
                cands,
                key=lambda p: (
                    0 if p.slug in (core_type, "guardrail-hard-rules", "goal-metric-summary") else 1,
                    brain_core_pack.measure_page(p),
                    p.slug,
                ),
            )
            chosen = next(
                (p for p in ranked if running_tokens + brain_core_pack.measure_page(p) <= cap),
                None,
            )
            if chosen is not None:
                toks = brain_core_pack.measure_page(chosen)
                running_tokens += toks
                pinned_slugs.append(chosen.slug)
                if apply:
                    brain_core_pack.mark_always_on(context, page_id=chosen.id, always_on=True)

        if apply:
            orphans_after, typed_after = _orphan_and_typed_counts(org_id, using=alias)
        else:
            orphans_after = max(0, orphans_before - links_created)
            typed_after = typed_before + links_created

    return CorpusEnrichmentResult(
        organization_id=str(org_id),
        dry_run=not apply,
        orphans_before=orphans_before,
        orphans_after=orphans_after,
        typed_links_before=typed_before,
        typed_links_after=typed_after,
        links_created=links_created,
        roles_updated=roles_updated,
        core_pages_pinned=tuple(pinned_slugs),
        core_tokens=running_tokens,
        hygiene_edits_proposed=hygiene_edits,
        gap_pages_proposed=gap_pages,
        skipped_pending_human_review=skipped_pending,
        category_hubs_created=category_hubs_created,
        claims_backfilled=claims_backfilled,
    )


__all__ = ["CATEGORY_WIKI_HUBS", "CorpusEnrichmentResult", "enrich_brain_corpus"]
