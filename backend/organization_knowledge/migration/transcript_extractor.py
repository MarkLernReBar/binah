"""Extract Brain pages from call/meeting transcripts.

A transcript is the richest Brain source: it contains what the client says,
what objections they hear, what decisions they make, and what works.

The raw transcript is stored as a source page (never edited).
The curator (Jev) extracts structured knowledge from it.

Usage in contract:
    sources:
      - kind: transcript
        path: /path/to/transcripts/
        speakers:
          client: [alex, taylor]
          binah: [sam, casey]
        extract:
          - decisions
          - objections
          - preferences
          - outcomes
          - competitors
          - buying-signals
          - open-questions
          - voice
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Any, Sequence


def extract_transcripts(
    transcript_dir: str,
    speakers: dict[str, list[str]] | None = None,
    extract: list[str] | None = None,
    competitor_names: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Extract Brain pages from transcript files.

    Returns a list of page dicts ready for the Brain.
    The raw transcript is stored as a source page.
    Extracted knowledge pages link back to it via evidence_by.
    """
    path = Path(transcript_dir)
    if not path.is_dir():
        return []

    import json
    import re
    all_pages = []
    transcript_files = (
        sorted(path.glob("**/*.txt")) + sorted(path.glob("**/*.md")) + sorted(path.glob("**/*.json"))
    )
    for transcript_file in transcript_files:
        raw = transcript_file.read_text(encoding="utf-8")
        
        if transcript_file.suffix == ".json":
            try:
                data = json.loads(raw, strict=False)
            except json.JSONDecodeError:
                cleaned = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', ' ', raw)
                try:
                    data = json.loads(cleaned, strict=False)
                except json.JSONDecodeError:
                    data = {"transcript": raw}
            metadata = data.get("metadata", {})
            content = data.get("transcript", raw)
            title = metadata.get("title", transcript_file.stem)
        else:
            content = raw
            title = transcript_file.stem.replace("-", " ").replace("_", " ").title()
        
        import re as _re
        slug = _re.sub(r'[^a-z0-9-]', '-', transcript_file.stem.lower())[:180]
        slug = _re.sub(r'-+', '-', slug).strip('-')
        slug = f"source-{slug}"[:200]

        # Store raw transcript as a source page (never edited)
        source_page = {
            "slug": slug,
            "title": f"Source: {title}",
            "page_type": "source",
            "body": content[:50000],  # bound page size
            "source_ref": str(transcript_file),
            "grounding": "sourced",
        }
        all_pages.append(source_page)

        # Extract knowledge from the transcript
        extracted = _extract_from_transcript(
            content, title, slug, speakers or {}, extract or [], competitor_names
        )
        # Every extracted page links back to the raw source via evidenced_by
        for page in extracted:
            page["body"] = f"{page['body']}\n\n---\n*Evidence: [[{title}]] (source: {transcript_file.name})*"
            page.setdefault("source_refs", []).append({
                "path": str(transcript_file),
                "kind": "transcript",
                "link_type": "evidenced_by",
                "target": slug,
            })
        all_pages.extend(extracted)

    return all_pages


def _extract_from_transcript(
    content: str,
    title: str,
    source_slug: str,
    speakers: dict[str, list[str]],
    extract: list[str],
    competitor_names: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Extract structured knowledge from a transcript.

    This is where Jev classification happens. For now, uses pattern matching.
    TODO: Wire in Jev for semantic extraction.
    """
    pages = []
    text = content.lower()

    # Decisions: "we decided", "let's go with", "the decision is"
    if "decisions" in extract or not extract:
        decision_patterns = [
            r"(?:we (?:decided|chose|settled on|agreed to)|the decision is|let(?:'s| us) go with)\s+(.+?)(?:\.|$)",
            r"(?:decision|agreed):\s*(.+?)(?:\.|$)",
        ]
        for pattern in decision_patterns:
            for match in re.finditer(pattern, content, re.IGNORECASE | re.MULTILINE):
                decision_text = (match.group(1) or "").strip()
                if len(decision_text) > 10:
                    pages.append({
                        "slug": f"decision-{abs(hash(decision_text)) % 10000:04d}",
                        "title": f"Decision: {decision_text[:60]}",
                        "page_type": "decision",
                        "body": f"**Context:** Extracted from {title}\n**Decision:** {decision_text}",
                        "source_ref": source_slug,
                        "grounding": "sourced",
                    })

    # Objections: "they said", "pushback", "concern", "resistance"
    if "objections" in extract or not extract:
        objection_patterns = [
            r"(?:they (?:said|mentioned|noted|raised)|the (?:concern|objection|pushback) (?:was|is)|\"([^\"]{10,200})\"\s*(?:is|was) (?:the|their) (?:concern|objection))",
        ]
        for pattern in objection_patterns:
            for match in re.finditer(pattern, content, re.IGNORECASE):
                objection_text = (match.group(1) if match.groups() else match.group(0)) or ""
                if objection_text and len(objection_text) > 10:
                    pages.append({
                        "slug": f"objection-{abs(hash(objection_text)) % 10000:04d}",
                        "title": f"Objection: {objection_text[:60]}",
                        "page_type": "objection",
                        "body": f"**Objection:** {objection_text}\n**Source:** {title}",
                        "source_ref": source_slug,
                        "grounding": "sourced",
                    })

    # Outcomes: "result was", "outcome", "what happened", "after that"
    if "outcomes" in extract or not extract:
        outcome_patterns = [
            r"(?:the (?:result|outcome|aftermath) (?:was|is)|what happened (?:was|is)|we (?:saw|got|had))\s+(.+?)(?:\.|$)",
        ]
        for pattern in outcome_patterns:
            for match in re.finditer(pattern, content, re.IGNORECASE | re.MULTILINE):
                outcome_text = (match.group(1) or "").strip()
                if len(outcome_text) > 10:
                    pages.append({
                        "slug": f"outcome-{abs(hash(outcome_text)) % 10000:04d}",
                        "title": f"Outcome: {outcome_text[:60]}",
                        "page_type": "outcome",
                        "body": f"**Action:** Extracted from {title}\n**Result:** {outcome_text}",
                        "source_ref": source_slug,
                        "grounding": "sourced",
                    })

    # Preferences: "we always", "we never", "prefer", "always do"
    if "preferences" in extract or not extract:
        pref_patterns = [
            r"(?:we (?:always|never|prefer|usually)|always (?:do|use|say)|never (?:do|use|say))\s+(.+?)(?:\.|$)",
        ]
        for pattern in pref_patterns:
            for match in re.finditer(pattern, content, re.IGNORECASE | re.MULTILINE):
                pref_text = (match.group(0) or "").strip()
                if len(pref_text) > 10:
                    pages.append({
                        "slug": f"preference-{abs(hash(pref_text)) % 10000:04d}",
                        "title": f"Preference: {pref_text[:60]}",
                        "page_type": "preference",
                        "body": pref_text,
                        "source_ref": source_slug,
                        "grounding": "sourced",
                    })

    # Competitors: battle-card insights from transcript mentions
    if "competitors" in extract or not extract:
        # The names to look for are the client's own data (fixtures/<client>/competitor_names.yaml).
        for comp in [str(name).lower() for name in competitor_names]:
            if comp in text:
                idx = text.find(comp)
                context = content[max(0, idx-100):idx+200].strip() if idx >= 0 else ""
                pages.append({
                    "slug": f"battle-card-{comp.replace(' ', '-')}",
                    "title": f"Battle Card: {comp.title()}",
                    "page_type": "battle-card",
                    "body": f"**Competitor:** {comp.title()}\n**Mentioned in:** {title}\n**Context:** {context}\n**Source:** {source_slug}",
                    "source_ref": source_slug,
                    "grounding": "sourced",
                })

    return pages
