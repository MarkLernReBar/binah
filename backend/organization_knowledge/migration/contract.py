"""Load and validate a Brain migration contract.

The contract is a YAML file that says:
- which schema to use (baseline@1)
- where the sources are
- how each source maps to page types
- which human overrides apply

Example:
    client: acme
    schema: baseline@1
    extensions: []
    sources:
      - kind: v2_brain_yaml
        path: claudedocs/acme/acme_brain.yaml
        type_mapping:
          company: company-description
          person: user
          fact: auto
      - kind: docs
        path: docs/acme/
        classify: auto
    overrides:
      - page: acme
        set_type: company-description
        set_confidence: human-stated
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from organization_knowledge.models import (
    BRAIN_PAGE_TYPE_KEYS,
    CONFIDENCE_LEVELS,
    PAGE_GROUPS,
    TIER_0_TYPES,
    VISIBILITY_LEVELS,
)


class ContractError(Exception):
    """The contract is invalid."""


@dataclass
class SourceSpec:
    kind: str
    path: str = ""
    type_mapping: dict[str, str] = field(default_factory=dict)
    objects: list[str] = field(default_factory=list)
    extract: list[str] = field(default_factory=list)
    classify_to: list[str] = field(default_factory=list)
    classify: str = "auto"
    options: dict[str, Any] = field(default_factory=dict)
    directory: Path = field(default_factory=Path.cwd, repr=False)

    @property
    def input_path(self) -> Path:
        return self.directory / self.path


@dataclass
class Override:
    page: str
    set_type: str = ""
    set_confidence: str = ""
    set_owner: str = ""
    set_visibility: str = ""
    set_review_ttl: int = 0


@dataclass
class MigrationContract:
    client: str
    schema: str = "baseline@1"
    extensions: list[str] = field(default_factory=list)
    sources: list[SourceSpec] = field(default_factory=list)
    overrides: list[Override] = field(default_factory=list)
    token_cap: int = 4000  # Tier 0 token cap (proposed rule)

    @property
    def tier_0_types(self) -> frozenset[str]:
        return TIER_0_TYPES

    @property
    def all_types(self) -> frozenset[str]:
        return BRAIN_PAGE_TYPE_KEYS | frozenset(self.extensions)


def load_contract(path: str | Path) -> MigrationContract:
    """Load and validate a migration contract from YAML."""
    p = Path(path)
    if not p.exists():
        raise ContractError(f"Contract not found: {path}")
    data = yaml.safe_load(p.read_text())
    if not isinstance(data, dict):
        raise ContractError("Contract must be a YAML mapping")

    client = data.get("client")
    if not client:
        raise ContractError("Contract must name a client")

    sources = []
    for s in data.get("sources", []):
        if "kind" not in s:
            raise ContractError(f"Source missing kind: {s}")
        # Validate type_mapping targets
        for v2_type, brain_type in (s.get("type_mapping") or {}).items():
            if brain_type != "auto" and brain_type not in BRAIN_PAGE_TYPE_KEYS:
                if brain_type not in (data.get("extensions") or []):
                    raise ContractError(
                        f"type_mapping target '{brain_type}' is not a valid page type"
                    )
        options = s.get("options") or {}
        if not isinstance(options, dict):
            raise ContractError("Source options must be a mapping")
        if s["kind"] != "gap_fill" and not str(s.get("path") or "").strip():
            raise ContractError(f"Source {s['kind']!r} must name a path")
        if s["kind"] != "gap_fill" and not (p.resolve().parent / str(s["path"])).exists():
            raise ContractError(f"Source does not exist: {s['path']}")
        sources.append(SourceSpec(
            kind=s["kind"],
            path=s.get("path", ""),
            type_mapping=s.get("type_mapping") or {},
            objects=s.get("objects") or [],
            extract=s.get("extract") or [],
            classify_to=s.get("classify_to") or [],
            classify=s.get("classify", "auto"),
            options=options,
            directory=p.resolve().parent,
        ))

    overrides = []
    for o in data.get("overrides", []):
        if "page" not in o:
            raise ContractError(f"Override missing page: {o}")
        conf = o.get("set_confidence", "")
        if conf and conf not in CONFIDENCE_LEVELS:
            raise ContractError(f"Invalid confidence: {conf}")
        # The override writer is validated too (D50 clause 4): this YAML is applied
        # straight into ``BrainPage.visibility``, so an unknown level would produce
        # a page no reader can honour. The override carries no target, so it can only
        # admit ``org`` -- a ``team``, ``role`` or ``private`` page needs a target and
        # is refused here with the reason rather than written unresolvable.
        visibility = str(o.get("set_visibility", "") or "").strip()
        if visibility and visibility not in VISIBILITY_LEVELS:
            raise ContractError(f"Invalid visibility level: {visibility}")
        if visibility and visibility != "org":
            raise ContractError(
                f"Visibility {visibility!r} is refused by a migration override: the "
                "override carries no team key, visibility roles or resolved author, so "
                "the page would be unresolvable. Set it through the review card instead."
            )
        overrides.append(Override(
            page=o["page"],
            set_type=o.get("set_type", ""),
            set_confidence=conf,
            set_owner=o.get("set_owner", ""),
            set_visibility=o.get("set_visibility", ""),
            set_review_ttl=o.get("set_review_ttl", 0),
        ))

    return MigrationContract(
        client=client,
        schema=data.get("schema", "baseline@1"),
        extensions=data.get("extensions") or [],
        sources=sources,
        overrides=overrides,
        token_cap=data.get("token_cap", 4000),
    )
