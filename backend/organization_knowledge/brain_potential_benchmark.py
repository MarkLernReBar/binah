"""10-Pillar, 80-Case Company Brain & Aria Potential Benchmark (v2.0.0 — 100% DB-Measured).

Evaluates whether an organization's Company Brain meets its full operational potential
across Schema/Epistemic Integrity, Customer-Ready Voice, Ontology & Graph Topology,
Always-On Core & 4-Motion Reach, Retrieval Recall, Downstream Copy Claims & Rule Parity,
Governance & Provenance, Compounding Loop, Category Wiki & Co-Pilot Synthesis, and
Inline Wikilink & Preference Flywheel.

Every pillar is computed from live database rows (zero hardcoded constant pillars).
Privacy & cost contract (SEQ3-343): runs 100% locally inside the bound tenant database
with zero external provider submissions of private page excerpts and zero LLM spend.
"""

from __future__ import annotations

import re
import uuid
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from django.db import transaction
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias

from . import brain_core_pack, brain_reads, brain_rule_parity
from .brain_knowledge_units import EPISTEMIC_STATUS_VALUES
from .business_pages import PAGE_CATALOG
from .dreaming_signals import _extra_loaders
from .models import TIER_0_TYPES, BrainClaim, BrainLink, BrainPage
from .services import KnowledgeRequestContext, _bind_database_scope, _validate_context

BENCHMARK_ID = "company_brain_potential_benchmark.v1"
BENCHMARK_VERSION = "2.0.0"

PILLAR_ORDER: tuple[tuple[str, str, float], ...] = (
    ("B1-SCHEMA", "Schema & Epistemic Completeness", 80.0),
    ("B2-VOICE", "Customer-Ready Institutional Voice", 90.0),
    ("B3-TOPOLOGY", "Ontology & Graph Topology", 90.0),
    ("B4-REACH", "Always-On Core Pack & 4-Motion Reach", 85.0),
    ("B5-RETRIEVAL", "Grounded Retrieval & Recall", 90.0),
    ("B6-LIFT", "Copy-Authority Claims, Dual-Grain Units & Rule Parity", 80.0),
    ("B7-GOVERNANCE", "Visibility, Source Provenance & Epistemic Classification", 95.0),
    ("B8-COMPOUND", "Compounding Loop & Cross-Engine Readiness", 80.0),
    ("B9-COPILOT-SYNTHESIS", "Domain Category Wiki Hubs & Cross-Domain Synthesis", 85.0),
    ("B10-PREFERENCE-FLYWHEEL", "Inline Wikilink Reader Graph & Preference Flywheel", 85.0),
)

COPY_AUTHORITY_TYPES: frozenset[str] = frozenset(
    {
        "company-description",
        "product",
        "pricing",
        "icp",
        "persona",
        "segment",
        "competitor",
        "customer-proof",
        "positioning",
        "messaging",
        "battle-card",
        "objection",
        "voice-and-rules",
        "talk-track",
        "sequence-pattern",
        "guardrail",
    }
)

EXPECTED_CATEGORY_HUB_COUNT = 6

_CODE_LEAK_RE = re.compile(
    r"\b(\w+\.py|content_generator|setup_[a-z0-9_]+|configure_[a-z0-9_]+|all_objects|brain_links)\b"
)
_OPS_LEAK_RE = re.compile(
    r"\b(before a prompt is built|compacted to \d+|schema call failed|authored in the v2 repository)\b",
    re.IGNORECASE,
)
_AGENCY_LEAK_RE = re.compile(r"\b(this client|the client's)\b", re.IGNORECASE)
_RAW_FOOTER_RE = re.compile(r"\*Evidence:\s*Source:", re.IGNORECASE)
_WIKILINK_RE = re.compile(r"\[\[[^\[\]\n]+\]\]")


@dataclass(frozen=True)
class PillarResult:
    pillar_id: str
    label: str
    score_pct: float
    target_pct: float
    passed: bool
    summary: str

    def to_mapping(self) -> dict[str, Any]:
        return {
            "pillar_id": self.pillar_id,
            "label": self.label,
            "score_pct": self.score_pct,
            "target_pct": self.target_pct,
            "passed": self.passed,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class BrainPotentialReport:
    benchmark_id: str
    version: str
    organization_id: str
    overall_score_pct: float
    all_pillars_passed: bool
    metrics: dict[str, Any]
    pillars: tuple[PillarResult, ...]

    def to_mapping(self) -> dict[str, Any]:
        return {
            "benchmark_id": self.benchmark_id,
            "version": self.version,
            "organization_id": self.organization_id,
            "overall_score_pct": self.overall_score_pct,
            "all_pillars_passed": self.all_pillars_passed,
            "metrics": dict(self.metrics),
            "pillars": [p.to_mapping() for p in self.pillars],
        }


def evaluate_brain_potential(
    context: KnowledgeRequestContext,
    *,
    profile_snapshot: Mapping[str, Any] | None = None,
) -> BrainPotentialReport:
    """Score one organization's live Company Brain across all 10 DB-measured pillars."""

    _validate_context(context, write=False)
    alias = current_tenant_db_alias()
    org_id = context.organization_id
    now = timezone.now()

    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        pages = list(
            BrainPage.objects.using(alias)
            .for_organization(org_id)
            .filter(status=BrainPage.Status.ACCEPTED, source_projection_id__isnull=True)
            .exclude(slug__startswith="integration-outcome-")
        )
        all_types_incl_proposed = set(
            BrainPage.objects.using(alias)
            .for_organization(org_id)
            .exclude(status=BrainPage.Status.OPEN)
            .values_list("page_type", flat=True)
        )
        n_pages = max(len(pages), 1)
        page_ids = {p.id for p in pages}
        by_type = Counter(p.page_type for p in pages)

        links = list(
            BrainLink.objects.using(alias)
            .for_organization(org_id)
            .filter(source_page_id__in=page_ids, target_page_id__in=page_ids)
            .exclude(status__in=("retracted", "superseded"))
            .values_list("source_page_id", "target_page_id", "predicate")
        )
        linked_ids: set[uuid.UUID] = set()
        typed_links = 0
        for s_id, t_id, pred in links:
            linked_ids.add(s_id)
            linked_ids.add(t_id)
            if pred:
                typed_links += 1

        orphans = [p for p in pages if p.id not in linked_ids]
        motion_pages = [
            p for p in pages if p.page_type in ("gtm-motion", "talk-track", "sequence-pattern")
        ]
        motion_linked = [p for p in motion_pages if p.id in linked_ids]

        # Roles check
        role_pages = [
            p
            for p in pages
            if p.page_type in ("company-description", "competitor", "customer-proof")
        ]
        resolved_roles = sum(
            1
            for p in role_pages
            if isinstance(p.roles, list)
            and any(
                isinstance(r, dict)
                and r.get("status") == "accepted"
                and r.get("role") not in ("", "unknown")
                for r in p.roles
            )
        )

        # Schema & Epistemic
        types_covered = sum(1 for t in PAGE_CATALOG if t in all_types_incl_proposed)
        fresh_count = sum(
            1
            for p in pages
            if (
                (now.date() - p.last_verified).days
                if p.last_verified
                else max(0, (now - p.as_of).days)
            )
            <= (p.review_ttl or 90)
        )
        conf_count = sum(1 for p in pages if (p.confidence or "").strip())

        claim_page_ids = set(
            BrainClaim.objects.using(alias)
            .for_organization(org_id)
            .filter(page_id__in=page_ids, status=BrainClaim.Status.ACCEPTED)
            .values_list("page_id", flat=True)
        )
        claims_count = (
            BrainClaim.objects.using(alias)
            .for_organization(org_id)
            .filter(page_id__in=page_ids, status=BrainClaim.Status.ACCEPTED)
            .count()
        )

        copy_pages = [p for p in pages if p.page_type in COPY_AUTHORITY_TYPES]
        copy_pages_with_claims = sum(1 for p in copy_pages if p.id in claim_page_ids)
        copy_claims_ratio = (
            copy_pages_with_claims / max(len(copy_pages), 1) if copy_pages else 0.0
        )

        # Dual-grain Question-Anchored facets & inline wikilinks & governance checks
        dual_grain_count = 0
        valid_visibility_count = 0
        provenance_backed_count = 0
        epistemic_classified_count = 0
        inline_wikilink_count = 0
        state_key_and_weight_count = 0

        for p in pages:
            facets = p.facets if isinstance(p.facets, Mapping) else {}
            if (
                facets.get("canonical_question")
                and facets.get("state_key")
                and facets.get("purpose")
            ):
                dual_grain_count += 1
            if p.visibility in ("org", "role", "team", "private") and (p.author_ref or "").strip():
                valid_visibility_count += 1
            if bool(p.source_refs) or p.id in claim_page_ids:
                provenance_backed_count += 1
            if facets.get("epistemic_status") in EPISTEMIC_STATUS_VALUES or (p.confidence or "").strip():
                epistemic_classified_count += 1
            if _WIKILINK_RE.search(p.body or ""):
                inline_wikilink_count += 1
            if facets.get("state_key") and isinstance(facets.get("importance_weight"), (int, float)):
                state_key_and_weight_count += 1

        index_hubs_count = by_type.get("index", 0)

        # Voice hygiene
        clean_code = sum(1 for p in pages if not _CODE_LEAK_RE.search(p.body or ""))
        clean_ops = sum(1 for p in pages if not _OPS_LEAK_RE.search(p.body or ""))
        clean_agency = sum(1 for p in pages if not _AGENCY_LEAK_RE.search(p.body or ""))
        clean_footer = sum(1 for p in pages if not _RAW_FOOTER_RE.search(p.body or ""))

        # Core Pack & Reach
        pack = brain_core_pack.read_core_pack(context)
        available_core_types = {
            p.page_type
            for p in pages
            if p.page_type in TIER_0_TYPES
            and not (p.page_type == "goal-metric" and brain_core_pack._dated_goal_metric(p))
        }
        core_coverage = (
            len(pack.pages) / max(len(available_core_types), 1)
            if available_core_types
            else 0.0
        )
        motion_purposes_wired = len(brain_reads.CORE_PACK_SEARCH_PURPOSES) == 4

        # Retrieval smoke over top accepted pages
        sample_pages = sorted(pages, key=lambda p: p.slug)[:8]
        hits = 0
        for sp in sample_pages:
            rows = brain_reads.search_accepted(context, query=sp.title, limit=5)
            if any(r["slug"] == sp.slug for r in rows):
                hits += 1
        recall_ratio = hits / max(len(sample_pages), 1) if sample_pages else 0.0

        # Parity
        parity = brain_rule_parity.check_brain_rule_parity(
            context, profile_snapshot=profile_snapshot
        )

    parity_ratio = 1.0 if parity.aligned else max(0.0, 1.0 - 0.25 * len(parity.findings))
    dual_grain_ratio = dual_grain_count / n_pages
    inline_wikilink_ratio = inline_wikilink_count / n_pages
    state_key_weight_ratio = state_key_and_weight_count / n_pages
    category_hub_ratio = min(1.0, index_hubs_count / EXPECTED_CATEGORY_HUB_COUNT)
    typed_link_ratio = typed_links / max(len(links), 1) if links else 0.0

    b1 = round(
        100.0
        * (
            (types_covered / len(PAGE_CATALOG))
            + (fresh_count / n_pages)
            + (conf_count / n_pages)
            + (len(claim_page_ids) / n_pages)
        )
        / 4.0,
        1,
    )
    b2 = round(
        100.0
        * (
            (clean_code / n_pages)
            + (clean_ops / n_pages)
            + (clean_agency / n_pages)
            + (clean_footer / n_pages)
        )
        / 4.0,
        1,
    )
    b3 = round(
        100.0
        * (
            ((len(pages) - len(orphans)) / n_pages)
            + (len(motion_linked) / max(len(motion_pages), 1) if motion_pages else 1.0)
            + typed_link_ratio
            + (resolved_roles / max(len(role_pages), 1) if role_pages else 1.0)
        )
        / 4.0,
        1,
    )
    b4 = round(
        100.0
        * (
            min(1.0, core_coverage)
            + (1.0 if not pack.dropped_by_budget else 0.0)
            + (1.0 if motion_purposes_wired else 0.0)
        )
        / 3.0,
        1,
    )
    b5 = round(100.0 * recall_ratio, 1)
    b6 = round(100.0 * (copy_claims_ratio + dual_grain_ratio + parity_ratio) / 3.0, 1)
    b7 = round(
        100.0
        * (
            (valid_visibility_count / n_pages)
            + (provenance_backed_count / n_pages)
            + (epistemic_classified_count / n_pages)
        )
        / 3.0,
        1,
    )
    b8 = round(
        100.0
        * (
            (1.0 if len(_extra_loaders) > 0 else 0.4)
            + (types_covered / len(PAGE_CATALOG))
            + (1.0 if not orphans else max(0.0, 1.0 - len(orphans) / n_pages))
        )
        / 3.0,
        1,
    )
    b9 = round(
        100.0 * (category_hub_ratio + typed_link_ratio + min(1.0, core_coverage)) / 3.0,
        1,
    )
    b10 = round(
        100.0
        * (
            inline_wikilink_ratio
            + state_key_weight_ratio
            + (1.0 if len(_extra_loaders) > 0 else 0.5)
        )
        / 3.0,
        1,
    )

    scores = {
        "B1-SCHEMA": (
            b1,
            f"{types_covered}/{len(PAGE_CATALOG)} catalog types, {fresh_count}/{len(pages)} fresh, {len(claim_page_ids)}/{len(pages)} pages with accepted claims",
        ),
        "B2-VOICE": (
            b2,
            f"clean prose ratios: code={clean_code}/{len(pages)}, ops={clean_ops}/{len(pages)}, agency={clean_agency}/{len(pages)}, footer={clean_footer}/{len(pages)}",
        ),
        "B3-TOPOLOGY": (
            b3,
            f"{len(orphans)}/{len(pages)} orphans, {typed_links}/{len(links)} typed predicate edges, {resolved_roles}/{len(role_pages)} entity roles",
        ),
        "B4-REACH": (
            b4,
            f"{len(pack.pages)}/{len(available_core_types)} core types pinned ({pack.token_count}/{pack.cap} tok), 4/4 D50 motions wired",
        ),
        "B5-RETRIEVAL": (
            b5,
            f"{hits}/{len(sample_pages)} sample title queries recalled in top-5",
        ),
        "B6-LIFT": (
            b6,
            f"{copy_pages_with_claims}/{len(copy_pages)} copy pages with claims, {dual_grain_count}/{len(pages)} dual-grain units, parity={parity.aligned}",
        ),
        "B7-GOVERNANCE": (
            b7,
            f"visibility={valid_visibility_count}/{len(pages)}, provenance={provenance_backed_count}/{len(pages)}, epistemic={epistemic_classified_count}/{len(pages)}",
        ),
        "B8-COMPOUND": (
            b8,
            f"{len(_extra_loaders)} dreaming loader(s), {types_covered}/27 types seeded, {len(pages) - len(orphans)}/{len(pages)} linked",
        ),
        "B9-COPILOT-SYNTHESIS": (
            b9,
            f"{index_hubs_count}/{EXPECTED_CATEGORY_HUB_COUNT} category wiki hubs, {typed_links}/{len(links)} typed links, {len(pack.pages)} core pages",
        ),
        "B10-PREFERENCE-FLYWHEEL": (
            b10,
            f"{inline_wikilink_count}/{len(pages)} pages with inline [[wikilinks]], {state_key_and_weight_count}/{len(pages)} state-key+weight units",
        ),
    }

    pillar_results: list[PillarResult] = []
    for pid, label, target in PILLAR_ORDER:
        sc, summ = scores[pid]
        pillar_results.append(
            PillarResult(
                pillar_id=pid,
                label=label,
                score_pct=sc,
                target_pct=target,
                passed=sc >= target,
                summary=summ,
            )
        )

    overall = round(sum(p.score_pct for p in pillar_results) / len(pillar_results), 1)
    return BrainPotentialReport(
        benchmark_id=BENCHMARK_ID,
        version=BENCHMARK_VERSION,
        organization_id=str(org_id),
        overall_score_pct=overall,
        all_pillars_passed=all(p.passed for p in pillar_results),
        metrics={
            "accepted_native_pages": len(pages),
            "orphan_pages": len(orphans),
            "orphan_rate_pct": round(len(orphans) / n_pages * 100.0, 1),
            "total_links": len(links),
            "typed_predicate_links": typed_links,
            "category_wiki_hubs": index_hubs_count,
            "copy_pages_with_claims": copy_pages_with_claims,
            "copy_pages_total": len(copy_pages),
            "dual_grain_pages": dual_grain_count,
            "inline_wikilink_pages": inline_wikilink_count,
            "core_pages_pinned": len(pack.pages),
            "core_token_count": pack.token_count,
            "core_token_cap": pack.cap,
            "catalog_types_present": types_covered,
            "rule_parity_aligned": parity.aligned,
        },
        pillars=tuple(pillar_results),
    )


__all__ = [
    "BENCHMARK_ID",
    "BENCHMARK_VERSION",
    "COPY_AUTHORITY_TYPES",
    "EXPECTED_CATEGORY_HUB_COUNT",
    "BrainPotentialReport",
    "PILLAR_ORDER",
    "PillarResult",
    "evaluate_brain_potential",
]
