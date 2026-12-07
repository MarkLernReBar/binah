"""Deterministic rule-owner parity checks between Company Brain pages and enforced configs (D49/D26).

Per D26 and D49 Ruling 2, the Company Brain carries human-readable prose and pointers while
deterministic engines and Context Profiles enforce operational constraints. This module checks
whether the organization's accepted Brain pages and its active ContextProfile constraints have
drifted apart — without executing any LLM call or mutating any configuration.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from django.db import transaction

from tenancy.connection_manager import current_tenant_db_alias

from . import brain_core_pack
from .models import BrainPage
from .services import READ_PERMISSION, KnowledgeRequestContext, _bind_database_scope, _validate_context

_WORD_RANGE_RE = re.compile(r"\b(\d{2,3})\s*(?:to|[-–—])\s*(\d{2,4})\s*words\b", re.IGNORECASE)
_REQUIRED_MOTION_SURFACES = frozenset(
    {"sequence_builder", "content_generation", "aria_platform", "research_engine"}
)


@dataclass(frozen=True)
class RuleParityFinding:
    code: str
    severity: str  # "drift" | "warning"
    brain_slug: str
    owner_surface: str
    message: str

    def to_mapping(self) -> dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "brain_slug": self.brain_slug,
            "owner_surface": self.owner_surface,
            "message": self.message,
        }


@dataclass(frozen=True)
class BrainRuleParityReport:
    organization_id: str
    aligned: bool
    checks_run: int
    findings: tuple[RuleParityFinding, ...]

    def to_mapping(self) -> dict[str, Any]:
        return {
            "organization_id": self.organization_id,
            "aligned": self.aligned,
            "checks_run": self.checks_run,
            "findings": [f.to_mapping() for f in self.findings],
        }


def check_brain_rule_parity(
    context: KnowledgeRequestContext,
    *,
    profile_snapshot: Mapping[str, Any] | None = None,
) -> BrainRuleParityReport:
    """Compare accepted Tier-0 Brain pages against a supplied ContextProfile snapshot (plain data)."""

    _validate_context(context, write=False)
    alias = current_tenant_db_alias()
    findings: list[RuleParityFinding] = []
    checks_run = 0

    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        accepted_pages = {
            p.slug: p
            for p in BrainPage.objects.using(alias)
            .for_organization(context.organization_id)
            .filter(
                status=BrainPage.Status.ACCEPTED,
                page_type__in=("icp", "voice-and-rules", "guardrail", "positioning", "company-description"),
            )
        }

        if profile_snapshot is not None:
            checks_run += 1
            prof_slug = str(profile_snapshot.get("slug") or "default")
            surfaces = set(profile_snapshot.get("applies_to_surfaces") or [])
            missing_surfaces = sorted(_REQUIRED_MOTION_SURFACES - surfaces)
            if missing_surfaces:
                findings.append(
                    RuleParityFinding(
                        code="profile_missing_motion_surfaces",
                        severity="drift",
                        brain_slug="icp",
                        owner_surface=f"brain_training.ContextProfile:{prof_slug}",
                        message=(
                            f"Default ContextProfile {prof_slug!r} omits motion surfaces: "
                            f"{', '.join(missing_surfaces)}."
                        ),
                    )
                )

            voice_pages = [
                p for p in accepted_pages.values() if p.page_type == "voice-and-rules"
            ]
            if voice_pages:
                checks_run += 1
                voice_page = voice_pages[0]
                match = _WORD_RANGE_RE.search(voice_page.body or "")
                raw_constraints = profile_snapshot.get("constraints")
                constraints = raw_constraints if isinstance(raw_constraints, Mapping) else {}
                if match and ("min_words" in constraints or "max_words" in constraints):
                    brain_min, brain_max = int(match.group(1)), int(match.group(2))
                    prof_min = constraints.get("min_words")
                    prof_max = constraints.get("max_words")
                    if (prof_min is not None and int(prof_min) != brain_min) or (
                        prof_max is not None and int(prof_max) != brain_max
                    ):
                        findings.append(
                            RuleParityFinding(
                                code="word_count_range_drift",
                                severity="drift",
                                brain_slug=voice_page.slug,
                                owner_surface=f"brain_training.ContextProfile:{prof_slug}.constraints",
                                message=(
                                    f"Brain page {voice_page.slug!r} states {brain_min}-{brain_max} words, "
                                    f"but ContextProfile constraints enforce {prof_min}-{prof_max}."
                                ),
                            )
                        )

        checks_run += 1
        pack = brain_core_pack.read_core_pack(context)
        if accepted_pages and pack.is_empty:
            findings.append(
                RuleParityFinding(
                    code="accepted_core_pages_unpinned",
                    severity="warning",
                    brain_slug=sorted(accepted_pages)[0],
                    owner_surface="organization_knowledge.brain_core_pack",
                    message=(
                        f"{len(accepted_pages)} accepted core-type Brain pages exist, "
                        f"but Always-On Core Pack is empty ({pack.empty_reason})."
                    ),
                )
            )

    has_drift = any(f.severity == "drift" for f in findings)
    return BrainRuleParityReport(
        organization_id=str(context.organization_id),
        aligned=not has_drift,
        checks_run=checks_run,
        findings=tuple(findings),
    )


__all__ = ["BrainRuleParityReport", "RuleParityFinding", "check_brain_rule_parity"]
