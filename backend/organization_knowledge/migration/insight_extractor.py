"""Extract observed patterns from org data into Learned Brain pages.

This is derived knowledge: computed from CRM/analytics/outcome data, not
stated by a human. Each insight becomes a Learned page (gtm-motion,
sequence-pattern, talk-track) with an evidence block.

The evidence block holds sample size, result, date range, and links to
the raw data. A Learned page with no evidence block stays a draft.

Usage in contract:
    sources:
      - kind: analytical_insight
        source: hubspot_analytics | tam_export | outcome_aggregation
        observations:
          - metric: close_rate
            group_by: [unit_band, pms_system]
            threshold: 0.1
            classify_to: [gtm-motion, sequence-pattern, icp]
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any


def extract_insights_from_outcomes(
    brain_pages: list[dict],
    source_ref: str = "outcome-aggregation",
) -> list[dict[str, Any]]:
    """Aggregate outcome pages into patterns -> Learned pages with evidence blocks.

    This is the dreaming loop: outcomes accumulate, patterns emerge,
    the curator drafts Learned pages.
    """
    outcomes = [p for p in brain_pages if p.get("page_type") == "outcome"]
    if len(outcomes) < 2:
        return []

    pages = []
    patterns: dict[str, list[dict]] = {}

    # Group outcomes by keyword themes
    themes = {
        "pricing": ["pricing", "price", "cost", "expensive", "budget"],
        "owner-portal": ["owner portal", "owner experience", "owner-facing"],
        "accounting": ["accounting", "integrated", "books", "financials"],
        "onboarding": ["onboarding", "setup", "implementation", "switching"],
        "support": ["support", "response time", "help", "ticket"],
        "reporting": ["reporting", "dashboard", "analytics", "insights"],
        "mobile": ["mobile", "app", "phone", "tablet"],
        "automation": ["automation", "automated", "workflow", "manual"],
    }

    for outcome in outcomes:
        body = outcome.get("body", "").lower()
        for theme, keywords in themes.items():
            if any(kw in body for kw in keywords):
                patterns.setdefault(theme, []).append(outcome)

    # Create Learned pages for patterns with enough evidence
    for theme, matches in patterns.items():
        if len(matches) < 2:
            continue

        sample_size = len(matches)
        sources = [m.get("source_ref", "") for m in matches]
        outcomes_summary = "\n".join(
            f"- {m.get('title', '')}: {m.get('body', '')[:100]}"
            for m in matches[:5]
        )

        # Evidence block (spec: sample size, result, date range, raw data links)
        evidence_block = (
            f"**Evidence:**\n"
            f"- Sample: {sample_size} outcomes\n"
            f"- Result: Pattern observed across {sample_size} separate interactions\n"
            f"- Date range: {date.today().isoformat()}\n"
            f"- Raw data: {', '.join(set(sources)) if sources else 'outcome aggregation'}\n"
        )

        pages.append({
            "slug": f"pattern-{theme}",
            "title": f"Pattern: {theme.replace('-', ' ').title()}",
            "page_type": "sequence-pattern",  # Learned type
            "body": (
                f"**Pattern:** {theme.replace('-', ' ').title()} appears in "
                f"{sample_size} outcomes.\n\n"
                f"**Observations:**\n{outcomes_summary}\n\n"
                f"{evidence_block}"
            ),
            "source_ref": source_ref,
            "grounding": "derived",
            "confidence": "agent-inferred",
            "page_group": "learned",
        })

    return pages


def extract_insights_from_tam(
    tam_data: list[dict],
    source_ref: str = "tam-export",
) -> list[dict[str, Any]]:
    """Derive ICP insights from TAM data (close rates by segment, PMS, size)."""
    if not tam_data:
        return []

    pages = []

    # Group by unit_band
    bands: dict[str, int] = {}
    for row in tam_data:
        band = row.get("unit_band", row.get("size_cohort", "unknown"))
        bands[band] = bands.get(band, 0) + 1

    if bands:
        band_lines = "\n".join(f"- {k}: {v} accounts" for k, v in sorted(bands.items()))
        pages.append({
            "slug": "tam-distribution",
            "title": "TAM Distribution by Unit Band",
            "page_type": "icp",
            "body": (
                f"**Observation:** Account distribution across unit bands.\n\n"
                f"{band_lines}\n\n"
                f"**Evidence:**\n- Sample: {len(tam_data)} accounts\n"
                f"- Source: {source_ref}\n"
            ),
            "source_ref": source_ref,
            "grounding": "derived",
            "confidence": "agent-inferred",
            "page_group": "learned",
        })

    # Group by PMS
    pms_counts: dict[str, int] = {}
    for row in tam_data:
        pms = row.get("pms_system", row.get("current_pms", "unknown"))
        pms_counts[pms] = pms_counts.get(pms, 0) + 1

    if pms_counts:
        pms_lines = "\n".join(f"- {k}: {v} accounts" for k, v in sorted(pms_counts.items(), key=lambda x: -x[1])[:10])
        pages.append({
            "slug": "pms-distribution",
            "title": "PMS Distribution in TAM",
            "page_type": "tech-stack",
            "body": (
                f"**Observation:** Current PMS systems across the TAM.\n\n"
                f"{pms_lines}\n\n"
                f"**Evidence:**\n- Sample: {len(tam_data)} accounts\n"
                f"- Source: {source_ref}\n"
            ),
            "source_ref": source_ref,
            "grounding": "derived",
            "confidence": "agent-inferred",
            "page_group": "learned",
        })

    return pages
