"""Run a Brain migration: extract sources, classify with Jev, write pages.

Run rules (from the spec):
- The curator classifies. For each source item, it picks the best page type.
- Imports start as drafts. Every imported page is status draft, confidence agent-inferred.
- Provenance is kept. Each page lists its source path in sources.
- No forced fits. Unclassifiable items become open-questions.
- Safe re-runs. A re-run updates drafts. It never overwrites an approved page.
- Migration report. Pages by type, by confidence, unclassified, conflicts, eval score.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from organization_knowledge.models import (
    BrainLink,
    BrainPage,
    PAGE_GROUPS,
    TIER_0_TYPES,
)
from organization_knowledge.migration.client_data import load_client_fixture, load_typed_links
from organization_knowledge.migration.contract import (
    ContractError,
    MigrationContract,
    Override,
    SourceSpec,
    load_contract,
)


@dataclass
class ImportResult:
    pages_created: int = 0
    pages_updated: int = 0
    pages_skipped: int = 0  # already approved, not overwritten
    unclassified: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    by_type: dict[str, int] = field(default_factory=dict)
    by_confidence: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


class BrainMigration:
    """Runs a migration contract against an organization's Brain."""

    def __init__(self, contract: MigrationContract, organization, *, dry_run: bool = False):
        self.contract = contract
        self.org = organization
        self.dry_run = dry_run
        self.result = ImportResult()
        self.outcomes: dict[str, dict[str, str]] = {}

    def run(self) -> ImportResult:
        self._remap_legacy_types()
        for source in self.contract.sources:
            self._process_source(source)
        self._apply_overrides()
        self._create_links()
        self._report()
        return self.result

    def _create_links(self) -> None:
        """Parse [[wikilinks]] from page bodies and create BrainLink records.

        Also creates typed links per the spec (competes_with, battle_card_for,
        targets, answers, supersedes, reports_to, owns, evidenced_by, conflicts_with).
        """
        import re
        from organization_knowledge.models import BrainLink

        wikilink_re = re.compile(r"\[\[([^\]|]+?)(?:\|([^\]]+?))?\]\]")
        pages = list(self.org.brain_pages.all()) if hasattr(self.org, 'brain_pages') else []
        if not pages:
            from organization_knowledge.models import BrainPage
            pages = list(BrainPage.objects.filter(organization=self.org))

        title_to_page = {}
        slug_to_page = {}
        for p in pages:
            slug_to_page[p.slug] = p
            title_to_page[p.title.lower()] = p

        created = 0
        for page in pages:
            for target_title, display in wikilink_re.findall(page.body or ""):
                t = target_title.lower()
                target = title_to_page.get(t) or slug_to_page.get(t.replace(" ", "-"))
                if not target or target.id == page.id:
                    continue
                existing = BrainLink.objects.filter(
                    organization=self.org, source_page=page, target_page=target
                ).first()
                if existing:
                    continue
                BrainLink.objects.create(
                    organization=self.org, source_page=page, target_page=target,
                    anchor_text=display or target_title,
                )
                created += 1

        # Typed links per spec, from the client's own fixture
        typed = load_typed_links(self.contract.client)
        for src_slug, tgt_slug, predicate in typed:
            src = slug_to_page.get(src_slug)
            tgt = slug_to_page.get(tgt_slug)
            if not src or not tgt or src.id == tgt.id:
                continue
            if BrainLink.objects.filter(
                organization=self.org, source_page=src, target_page=tgt, anchor_text=predicate
            ).first():
                continue
            BrainLink.objects.create(
                organization=self.org, source_page=src, target_page=tgt,
                anchor_text=predicate,
            )
            created += 1

        self.result.warnings.append(f"Created {created} links")

    def _remap_legacy_types(self) -> None:
        """Remap legacy page types to the spec's 28 types."""
        remap = {
            "company": "company-description",
            "person": "user",
            "play": "talk-track",
            "fact": "goal-metric",  # default; overrides will refine
            "concept": "glossary",
            "account": "customer-proof",
        }
        if self.dry_run:
            return
        for old_type, new_type in remap.items():
            pages = BrainPage.objects.filter(
                organization=self.org, page_type=old_type
            )
            count = 0
            for page in pages:
                page.page_type = new_type
                page.page_group = PAGE_GROUPS.get(new_type, "evergreen")
                page.save()
                count += 1
            if count:
                self.result.warnings.append(f"Remapped {count} pages: {old_type} -> {new_type}")

    def _process_source(self, source: SourceSpec) -> None:
        if source.kind == "v2_brain_yaml":
            self._process_v2_yaml(source)
        elif source.kind == "docs":
            self._process_docs(source)
        elif source.kind == "enrichment_results":
            self._process_enrichment(source)
        elif source.kind == "transcript":
            self._process_transcript(source)
        elif source.kind == "v2_master_prompt":
            self._process_master_prompt(source)
        elif source.kind == "v2_icp_blueprint":
            self._process_icp_blueprint(source)
        elif source.kind == "v2_messaging_patterns":
            self._process_messaging_patterns(source)
        elif source.kind == "v2_exemplar_library":
            self._process_exemplar_library(source)
        elif source.kind == "analytical_insight":
            self._process_analytical_insight(source)
        elif source.kind == "gap_fill":
            self._process_gap_fill(source)
        else:
            raise ContractError(f"Unknown source kind: {source.kind}")

    def _process_v2_yaml(self, source: SourceSpec) -> None:
        """Process a V2 brain YAML file."""
        path = source.input_path
        if not path.exists():
            raise ContractError(f"Source not found: {source.path}")

        data = yaml.safe_load(path.read_text())
        pages = (data.get("brain") or {}).get("pages", [])
        if not pages:
            # Try top-level pages key
            pages = data.get("pages", [])

        for page_data in pages:
            v2_type = page_data.get("type", "")
            title = page_data.get("title", page_data.get("id", ""))
            slug = page_data.get("id", title.lower().replace(" ", "-"))

            # Map V2 type to Brain type
            mapped_type = self._map_type(v2_type, source)
            if mapped_type is None:
                self.result.unclassified.append(f"{slug} (v2 type: {v2_type})")
                mapped_type = "open-question"

            self._write_page(
                slug=slug,
                title=title,
                page_type=mapped_type,
                body=page_data.get("body", ""),
                source_ref=source.path,
                claims=page_data.get("claims", []),
                value=page_data.get("value", ""),
                grounding=page_data.get("grounding", "derived"),
            )

    def _process_docs(self, source: SourceSpec) -> None:
        """Process a directory of markdown docs."""
        path = source.input_path
        if not path.is_dir():
            raise ContractError(f"Source not found: {source.path}")

        for md_file in sorted(path.glob("**/*.md")):
            content = md_file.read_text(encoding="utf-8")
            title = md_file.stem.replace("-", " ").replace("_", " ").title()
            slug = md_file.stem.lower()

            mapped_type = self._classify_by_keywords(title, content, source.classify_to)
            if mapped_type is None:
                self.result.unclassified.append(f"{slug} (doc: {md_file.name})")
                mapped_type = "open-question"

            self._write_page(
                slug=slug,
                title=title,
                page_type=mapped_type,
                body=content[:10000],  # bound page size
                source_ref=str(Path(source.path) / md_file.relative_to(path)),
            )

    def _process_enrichment(self, source: SourceSpec) -> None:
        """Process enrichment results (company data)."""
        path = source.input_path
        if not path.exists():
            raise ContractError(f"Source not found: {source.path}")

        data = json.loads(path.read_text())
        items = data if isinstance(data, list) else [data]
        for item in items:
            name = item.get("company_name", item.get("name", ""))
            if not name:
                continue
            slug = name.lower().replace(" ", "-")[:200]

            mapped_type = source.classify_to[0] if source.classify_to else "account"
            self._write_page(
                slug=slug,
                title=name,
                page_type=mapped_type,
                body=json.dumps(item, indent=2)[:5000],
                source_ref=source.path,
            )

    def _process_transcript(self, source: SourceSpec) -> None:
        """Process call/meeting transcripts."""
        from organization_knowledge.migration.transcript_extractor import extract_transcripts
        speakers = source.options.get("speakers", {})
        extract_kinds = source.options.get("extract", source.extract)
        competitor_names = load_client_fixture(self.contract.client, "competitor_names") or []
        pages = extract_transcripts(str(source.input_path), speakers, extract_kinds, competitor_names)
        for page_data in pages:
            self._write_page(**page_data)

    def _process_master_prompt(self, source: SourceSpec) -> None:
        """Extract positioning, voice-and-rules, persona, guardrail from master prompt."""
        from organization_knowledge.migration.legacy_source_readers import extract_master_prompt
        pages = extract_master_prompt(str(source.input_path), self.contract.client)
        for page_data in pages:
            self._write_page(**page_data)

    def _process_icp_blueprint(self, source: SourceSpec) -> None:
        """Extract ICP and persona from the ICP blueprint."""
        from organization_knowledge.migration.legacy_source_readers import extract_icp_blueprint
        pages = extract_icp_blueprint(str(source.input_path), self.contract.client)
        for page_data in pages:
            self._write_page(**page_data)

    def _process_messaging_patterns(self, source: SourceSpec) -> None:
        """Extract messaging patterns."""
        from organization_knowledge.migration.legacy_source_readers import extract_messaging_patterns
        pages = extract_messaging_patterns(str(source.input_path))
        for page_data in pages:
            self._write_page(**page_data)

    def _process_exemplar_library(self, source: SourceSpec) -> None:
        """Extract talk tracks from the exemplar library."""
        from organization_knowledge.migration.legacy_source_readers import extract_exemplar_library
        pages = extract_exemplar_library(str(source.input_path), self.contract.client)
        for page_data in pages:
            self._write_page(**page_data)

    def _process_gap_fill(self, source: SourceSpec) -> None:
        """Fill known gaps with source-backed content."""
        from organization_knowledge.migration.gap_filler import fill_known_gaps
        pages = fill_known_gaps(self.contract.client, source.path or "gap-filler")
        for page_data in pages:
            self._write_page(**page_data)

    def _process_analytical_insight(self, source: SourceSpec) -> None:
        """Extract observed patterns from outcome data and TAM."""
        from organization_knowledge.migration.insight_extractor import (
            extract_insights_from_outcomes,
            extract_insights_from_tam,
        )
        # First, aggregate outcomes we've already imported
        all_pages = list(self.outcomes.values())
        outcome_insights = extract_insights_from_outcomes(all_pages, source.path)
        for page_data in outcome_insights:
            self._write_page(**page_data)

        # Then TAM insights if TAM data is available
        tam_path = source.input_path / "tam_export.json"
        if tam_path.exists():
            import json
            tam_data = json.loads(tam_path.read_text())
            tam_insights = extract_insights_from_tam(tam_data, str(Path(source.path) / "tam_export.json"))
            for page_data in tam_insights:
                self._write_page(**page_data)

    def _map_type(self, v2_type: str, source: SourceSpec) -> str | None:
        """Map a V2 type to a Brain type using the contract's type_mapping."""
        mapped = source.type_mapping.get(v2_type)
        if mapped and mapped != "auto":
            return mapped
        if mapped == "auto":
            return self._classify_by_keywords(v2_type, "", source.classify_to)
        # Direct match to a Brain type
        if v2_type in self.contract.all_types:
            return v2_type
        return None

    def _classify_by_keywords(
        self, title: str, content: str, allowed: list[str]
    ) -> str | None:
        """Identify one of the allowed types using the source vocabulary."""
        text = f"{title} {content}".lower()
        heuristics = {
            "company-description": ["about", "who we are", "company", "description"],
            "competitor": ["competitor", "competing", "versus", "alternative"],
            "persona": ["persona", "buyer", "role", "title"],
            "objection": ["objection", "concern", "pushback", "resistance"],
            "pricing": ["pricing", "price", "cost", "plan", "tier"],
            "positioning": ["positioning", "differentiat", "category", "value prop"],
            "messaging": ["messaging", "pillar", "message", "pitch"],
            "guardrail": ["guardrail", "never say", "compliance", "legal"],
            "tech-stack": ["tech stack", "integration", "tool", "software"],
            "buying-signal": ["signal", "trigger", "hiring", "funding", "expansion"],
            "talk-track": ["talk track", "script", "call", "conversation"],
            "decision": ["decision", "decided", "adr", "chose"],
            "preference": ["preference", "always", "never", "prefer"],
            "goal-metric": ["goal", "quota", "target", "okr", "metric"],
            "user": ["person", "role", "team", "reports to"],
            "product": ["product", "feature", "does what"],
            "segment": ["segment", "vertical", "size band", "cohort"],
            "glossary": ["glossary", "term", "definition", "means"],
            "open-question": ["unknown", "open question", "gap", "do not know"],
            "outcome": ["outcome", "result", "what happened", "after"],
        }
        for page_type, keywords in heuristics.items():
            if allowed and page_type not in allowed:
                continue
            for kw in keywords:
                if kw in text:
                    return page_type
        return None

    def _write_page(
        self,
        *,
        slug: str,
        title: str,
        page_type: str,
        body: str,
        source_ref: str = "",
        source_refs: list | None = None,
        claims: list | None = None,
        value: str = "",
        grounding: str = "derived",
    ) -> None:
        """Write a Brain page. Safe re-runs: never overwrite approved pages."""
        import re as _re
        slug = _re.sub(r'[^a-z0-9-]', '-', slug.lower())[:200]
        slug = _re.sub(r'-+', '-', slug).strip('-')
        # Determine confidence from grounding
        confidence = {
            "sourced": "agent-inferred",  # spec: even human-written sources start agent-inferred
            "derived": "agent-inferred",
            "proposed": "unverified",
        }.get(grounding, "agent-inferred")

        # Check for existing page (safe re-run)
        existing = BrainPage.objects.filter(
            organization=self.org, slug=slug
        ).first()

        if existing and existing.status == BrainPage.Status.ACCEPTED:
            self.result.pages_skipped += 1
            return

        if page_type == "outcome":
            self.outcomes[slug] = {"page_type": page_type, "body": body, "title": title, "source_ref": source_ref}
        else:
            self.outcomes.pop(slug, None)

        if self.dry_run:
            self.result.pages_created += 1
            self.result.by_type[page_type] = self.result.by_type.get(page_type, 0) + 1
            self.result.by_confidence[confidence] = self.result.by_confidence.get(confidence, 0) + 1
            return

        # Build body with provenance
        full_body = body
        if claims:
            claim_lines = "\n".join(
                f"- {c.get('text', '')} (source: {c.get('cite', 'unknown')})"
                for c in claims
            )
            full_body = f"{body}\n\n**Claims:**\n{claim_lines}"
        if value:
            full_body = f"{full_body}\n\n**Value:** {value}"

        # Write or update
        defaults = {
            "page_type": page_type,
            "title": title,
            "body": full_body,
            "status": BrainPage.Status.PROPOSED,  # spec: imports start as drafts
            "as_of": datetime.now(timezone.utc),
            "author_kind": BrainPage.AuthorKind.SYSTEM,
            "author_ref": f"migration:{self.contract.client}",
            "confidence": confidence,
            "visibility": "org",
            "page_group": PAGE_GROUPS.get(page_type, "evergreen"),
            "source_refs": source_refs or ([{"path": source_ref, "kind": "migration"}] if source_ref else None),
        }

        if existing:
            for k, v in defaults.items():
                setattr(existing, k, v)
            existing.save()
            self.result.pages_updated += 1
        else:
            BrainPage.objects.create(organization=self.org, slug=slug, **defaults)
            self.result.pages_created += 1


        self.result.by_type[page_type] = self.result.by_type.get(page_type, 0) + 1
        self.result.by_confidence[confidence] = self.result.by_confidence.get(confidence, 0) + 1

    def _apply_overrides(self) -> None:
        """Apply human overrides from the contract."""
        for override in self.contract.overrides:
            page = BrainPage.objects.filter(
                organization=self.org, slug=override.page
            ).first()
            if not page:
                self.result.warnings.append(f"Override target not found: {override.page}")
                continue
            if page.status == BrainPage.Status.ACCEPTED:
                # Still fix type if override specifies a different one
                if override.set_type and page.page_type != override.set_type:
                    page.page_type = override.set_type
                    page.page_group = PAGE_GROUPS.get(override.set_type, "evergreen")
                    if not self.dry_run:
                        page.save()
                self.result.pages_skipped += 1
                continue
            if override.set_type:
                page.page_type = override.set_type
                page.page_group = PAGE_GROUPS.get(override.set_type, "evergreen")
            if override.set_confidence:
                page.confidence = override.set_confidence
            if override.set_owner:
                page.author_ref = override.set_owner
            if override.set_visibility:
                page.visibility = override.set_visibility
            if override.set_review_ttl:
                page.review_ttl = override.set_review_ttl
            if not self.dry_run:
                page.save()

    def _report(self) -> None:
        """Print the migration report."""
        r = self.result
        print(f"\n{'='*60}")
        print(f"Brain Migration Report: {self.contract.client}")
        print(f"{'='*60}")
        print(f"Pages created:  {r.pages_created}")
        print(f"Pages updated:  {r.pages_updated}")
        print(f"Pages skipped:  {r.pages_skipped} (already approved)")
        print(f"\nBy type:")
        for t, n in sorted(r.by_type.items(), key=lambda x: -x[1]):
            tier = " [Tier 0]" if t in TIER_0_TYPES else ""
            print(f"  {t}: {n}{tier}")
        print(f"\nBy confidence:")
        for c, n in sorted(r.by_confidence.items(), key=lambda x: -x[1]):
            print(f"  {c}: {n}")
        if r.unclassified:
            print(f"\nUnclassified ({len(r.unclassified)}):")
            for item in r.unclassified[:10]:
                print(f"  - {item}")
        if r.conflicts:
            print(f"\nConflicts ({len(r.conflicts)}):")
            for item in r.conflicts[:10]:
                print(f"  - {item}")
        if r.warnings:
            print(f"\nWarnings:")
            for w in r.warnings:
                print(f"  - {w}")
        tier0 = sum(n for t, n in r.by_type.items() if t in TIER_0_TYPES)
        print(f"\nTier 0 pages: {tier0} (cap: {self.contract.token_cap} tokens)")
        print(f"{'='*60}")
