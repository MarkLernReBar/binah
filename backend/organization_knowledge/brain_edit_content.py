"""Validated provenance snapshots, independent of acceptance and verification."""
from __future__ import annotations

import json
from datetime import date
from typing import Literal, TypedDict

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue


class SourceStatePayload(TypedDict):
    as_of: str
    source_refs: list[dict[str, JsonValue] | str] | None
    confidence: Literal["", "human-stated", "agent-inferred", "unverified"]
    last_verified: str | None
    review_ttl: int | None


class SourceState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    as_of: AwareDatetime
    source_refs: list[dict[str, JsonValue] | str] | None
    confidence: Literal["", "human-stated", "agent-inferred", "unverified"]
    last_verified: date | None
    review_ttl: int | None = Field(ge=1)


def source_state(page) -> SourceState:
    return SourceState(as_of=page.as_of, source_refs=page.source_refs,
                       confidence=page.confidence, last_verified=page.last_verified,
                       review_ttl=page.review_ttl)


def source_reason(base: SourceState, proposed: SourceState) -> str:
    def describe(state: SourceState) -> str:
        expiry = "not recorded"
        if state.review_ttl is not None:
            from datetime import timedelta
            expiry = str((state.last_verified or state.as_of.date()) + timedelta(days=state.review_ttl))
        return (f"Sources: {json.dumps(state.source_refs, sort_keys=True, ensure_ascii=False)}; "
                f"confidence: {state.confidence or 'not recorded'}; source date: {state.as_of.isoformat()}; "
                f"verification: {state.last_verified or 'not recorded'}; "
                f"review TTL days: {state.review_ttl if state.review_ttl is not None else 'not recorded'}; "
                f"stale after: {expiry}.")
    return f"Curated page correction. Previous source state — {describe(base)} Proposed source state — {describe(proposed)} Acceptance does not verify the source."


def apply_source_state(page, state: SourceState | None) -> list[str]:
    # A legacy revision has unknown provenance; never inherit the newer body's sources.
    page.source_refs = state.source_refs if state else None
    page.confidence = state.confidence if state else ("" if page.confidence == "" else "unverified")
    page.last_verified = state.last_verified if state else None
    page.review_ttl = state.review_ttl if state else None
    if state:
        page.as_of = state.as_of
    return ["source_refs", "confidence", "last_verified", "review_ttl", "as_of"]
