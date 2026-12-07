"""Extract Brain page content from a client's legacy (V2) sources.

Each extractor reads a specific V2 source and produces structured page data
ready for the Brain. The source content is the authority — we extract, not invent.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from organization_knowledge.migration.client_data import load_client_fixture


def _add_evidence_link(page: dict, source_path: str) -> dict:
    """Add a wikilink back to the raw source in the page body."""
    source_name = Path(source_path).stem.replace("-", " ").replace("_", " ").title()
    page["body"] = f"{page['body']}\n\n---\n*Evidence: [[Source: {source_name}]] (source: {Path(source_path).name})*"
    page.setdefault("source_refs", []).append({
        "path": source_path,
        "kind": "v2_source",
        "link_type": "evidenced_by",
    })
    return page



def extract_master_prompt(blueprints_path: str, client: str) -> list[dict[str, Any]]:
    """Extract positioning, voice-and-rules, persona, guardrail from the master prompt.

    Source: ``<client>_launch_blueprints.py`` -> ``<CLIENT>_MASTER_PROMPT``. The variable and the
    ``ABOUT <CLIENT>`` heading are named from the contract's client slug. The product and pricing
    wording is the client's own and comes from ``fixtures/<client>/master_prompt_pages.yaml``;
    a client with no such file gets no product or pricing page from this reader.
    """
    text = Path(blueprints_path).read_text()
    marker = client.upper()
    variable = f"{marker}_MASTER_PROMPT"
    # Find the master prompt string
    match = re.search(re.escape(variable) + r' = """(.*?)"""', text, re.DOTALL)
    if not match:
        return []
    prompt = match.group(1)
    source_ref = f"{Path(blueprints_path).name}:{variable}"
    templates = load_client_fixture(client, "master_prompt_pages") or {}

    pages = []

    # Positioning: the "ABOUT <CLIENT>" section
    about_match = re.search(re.escape(f"ABOUT {marker}") + r'\n(.*?)(?=\n\s*\n|\Z)', prompt, re.DOTALL)
    if about_match:
        pages.append({
            "slug": "positioning",
            "title": "Positioning",
            "page_type": "positioning",
            "body": about_match.group(1).strip(),
            "source_ref": source_ref,
            "grounding": "sourced",
        })

    # Voice-and-rules: "TONE & STYLE RULES" section
    tone_match = re.search(r'TONE & STYLE RULES\n(.*?)(?=\n\s*\n|\Z)', prompt, re.DOTALL)
    if tone_match:
        pages.append({
            "slug": "voice-and-rules",
            "title": "Voice and Rules",
            "page_type": "voice-and-rules",
            "body": tone_match.group(1).strip(),
            "source_ref": source_ref,
            "grounding": "sourced",
        })

    # Persona: "TARGET PERSONA" section
    persona_match = re.search(r'TARGET PERSONA\n(.*?)(?=\n\s*\n|\Z)', prompt, re.DOTALL)
    if persona_match:
        pages.append({
            "slug": "persona-operators",
            "title": "Persona: Property Management Operators",
            "page_type": "persona",
            "body": persona_match.group(1).strip(),
            "source_ref": source_ref,
            "grounding": "sourced",
        })

    # Product: from the about section (products mentioned)
    about_text = about_match.group(1) if about_match else ""
    product_match = re.search(
        "(" + re.escape(client.title()) + r' (?:also )?offers?[^.]+\.)', about_text
    )
    if product_match and templates.get("product_body"):
        pages.append({
            "slug": f"product-{client}",
            "title": templates.get("product_title", "Product"),
            "page_type": "product",
            "body": templates["product_body"].replace("{excerpt}", product_match.group(1)),
            "source_ref": source_ref,
            "grounding": "sourced",
        })

    # Pricing: from the prompt if mentioned
    pricing_match = re.search(r'(?:pricing|price|cost|ACV|deal size|sales cycle)[^.]*\.', prompt, re.IGNORECASE)
    if pricing_match and templates.get("pricing_body"):
        pages.append({
            "slug": f"pricing-{client}",
            "title": templates.get("pricing_title", "Pricing"),
            "page_type": "pricing",
            "body": templates["pricing_body"].replace("{excerpt}", pricing_match.group(0)),
            "source_ref": source_ref,
            "grounding": "sourced",
        })

    # Guardrails: "HARD RULES" section
    rules_match = re.search(r'HARD RULES.*?\n(.*?)(?=\n\s*\n|\Z)', prompt, re.DOTALL)
    if rules_match:
        pages.append({
            "slug": "guardrail-hard-rules",
            "title": "Guardrails: Hard Rules",
            "page_type": "guardrail",
            "body": rules_match.group(1).strip(),
            "source_ref": source_ref,
            "grounding": "sourced",
        })

    return [_add_evidence_link(p, blueprints_path) for p in pages]


def extract_icp_blueprint(icp_path: str, client: str) -> list[dict[str, Any]]:
    """Extract ICP and persona pages from the client's ICP blueprint YAML.

    Source: ``<client>_icp_blueprint.yaml``; the page cites the file it was read from.
    """
    import yaml
    data = yaml.safe_load(Path(icp_path).read_text())
    pages = []

    icp = data.get("icp", {})
    if icp:
        # Build ICP page body
        body_parts = []
        account_def = icp.get("account_definition", {})
        if account_def:
            body_parts.append(f"**Business type:** {account_def.get('business_type', '')}")
            must = account_def.get("must", [])
            if must:
                body_parts.append("**Must:**")
                for m in must:
                    body_parts.append(f"- {m.get('rule', '')}")
            strong = account_def.get("strong", [])
            if strong:
                body_parts.append("**Strong signals:**")
                for s in strong:
                    body_parts.append(f"- {s.get('rule', '')}")
            exclude = account_def.get("exclude_from_icp", [])
            if exclude:
                body_parts.append("**Exclude:**")
                for e in exclude:
                    body_parts.append(f"- {e}")

        personas = icp.get("personas", {})
        if personas:
            body_parts.append(f"**Personas:** {', '.join(personas.get('titles', []))}")

        pages.append({
            "slug": "icp",
            "title": "ICP",
            "page_type": "icp",
            "body": "\n".join(body_parts),
            "source_ref": Path(icp_path).name,
            "grounding": "sourced",
        })

    return [_add_evidence_link(p, icp_path) for p in pages]


def extract_messaging_patterns(patterns_path: str) -> list[dict[str, Any]]:
    """Extract messaging patterns from create_messaging_patterns.py.

    Source: create_messaging_patterns.py -> PATTERNS
    """
    text = Path(patterns_path).read_text()
    pages = []

    # Find all pattern names and descriptions
    pattern_matches = re.finditer(
        r'"name":\s*"([^"]+)".*?"description":\s*"""(.*?)"""',
        text, re.DOTALL
    )
    for match in pattern_matches:
        name = match.group(1)
        desc = match.group(2).strip()
        slug = name.lower().replace(" ", "-")[:200]

        pages.append({
            "slug": f"messaging-{slug}",
            "title": f"Messaging: {name}",
            "page_type": "messaging",
            "body": desc,
            "source_ref": Path(patterns_path).name,
            "grounding": "sourced",
        })

    return [_add_evidence_link(p, patterns_path) for p in pages]


def extract_exemplar_library(exemplar_path: str, client: str) -> list[dict[str, Any]]:
    """Extract talk tracks from the client's exemplar library.

    Source: ``<CLIENT>_EXEMPLAR_LIBRARY.md``; the page cites the file it was read from.
    """
    text = Path(exemplar_path).read_text()
    pages = []

    # Extract sections as talk tracks
    section_matches = re.finditer(
        r'### (\d+[A-Z]?\.\s*.+?)\n\*\*When to use:\*\*\s*(.+?)\n.*?```(.*?)```',
        text, re.DOTALL
    )
    for match in section_matches:
        name = match.group(1).strip()
        when = match.group(2).strip()
        script = match.group(3).strip()
        slug = re.sub(r'[^a-z0-9-]', '-', name.lower())[:200]

        pages.append({
            "slug": f"talk-track-{slug}",
            "title": f"Talk Track: {name}",
            "page_type": "talk-track",
            "body": f"**When to use:** {when}\n\n**Script:**\n{script}",
            "source_ref": Path(exemplar_path).name,
            "grounding": "sourced",
        })

    return [_add_evidence_link(p, exemplar_path) for p in pages]


def extract_brain_yaml_facts(brain_yaml_path: str) -> list[dict[str, Any]]:
    """Extract goal-metric and guardrail pages from the brain YAML's facts.

    Source: the client's brain YAML -> facts, plays
    """
    import yaml
    data = yaml.safe_load(Path(brain_yaml_path).read_text())
    pages = []

    for page in (data.get("brain", {}).get("pages", [])):
        page_type = page.get("type", "")
        title = page.get("title", "")
        slug = page.get("id", title.lower().replace(" ", "-"))
        body = page.get("body", [])
        claims = page.get("claims", [])
        value = page.get("value", "")

        if page_type == "fact" and value:
            # Facts with values become goal-metrics or buying-signals
            body_text = "\n".join(body) if isinstance(body, list) else str(body)
            claim_text = "\n".join(
                f"- {c.get('text', '')} (source: {c.get('cite', 'unknown')})"
                for c in claims
            ) if claims else ""

            pages.append({
                "slug": slug,
                "title": title,
                "page_type": "goal-metric",
                "body": f"{body_text}\n\n**Value:** {value}\n\n**Claims:**\n{claim_text}",
                "source_ref": brain_yaml_path,
                "grounding": page.get("grounding", "derived"),
            })

        elif page_type == "play":
            body_text = "\n".join(body) if isinstance(body, list) else str(body)
            pages.append({
                "slug": slug,
                "title": title,
                "page_type": "talk-track",
                "body": body_text,
                "source_ref": brain_yaml_path,
                "grounding": page.get("grounding", "derived"),
            })

    return [_add_evidence_link(p, brain_yaml_path) for p in pages]
