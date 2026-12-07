"""Effect-ledger projection beside the knowledge graph (Ruling 2, 2026-09-27).

Governed actions are NOT knowledge nodes. What an action *did* is recorded in
the effect ledger (:class:`KnowledgeEffectLedgerEntry`, a claim-citable
projection of :class:`KnowledgeOutcomeObservation`) and cited by claims; the
action itself never enters the graph, the wiki index, or the Brain canvas.

This module is the single graph-admission authority for effect-record claim
types. Frontend copies of these constants are documented mirrors, not
independent authorities.

Migration boundary: this is NOT ``task_outbox.effect_ledger`` (the A6.9
effect-once uniqueness and receipt substrate written by
``backend/core/disposition_effects.py``). The knowledge-side ledger reserves
nothing, replays nothing, and is never a second uniqueness authority;
idempotency is solely a child of ``observe_outcome``'s existing
``(organization, idempotency_key)`` constraint, written in the same
transaction and RLS bind. The observation row remains the immutable
source-of-truth record.
"""

from __future__ import annotations

import uuid
from typing import Any, Iterable, Mapping

from django.db import IntegrityError, transaction

from .governance_models import KnowledgeEffectLedgerEntry, KnowledgeOutcomeObservation

#: Claim types that record an action, not knowledge. Registered by
#: ``backend/ai_agents/knowledge_outcome_service.py`` (unchanged here); this
#: tuple is the graph-admission authority that keeps them out of every node
#: population: snapshot concepts/entities/edges, wiki index rows, and the
#: Brain canvas.
EFFECT_RECORD_CLAIM_TYPES: frozenset[str] = frozenset(
    {
        "governed_action_outcome",
        "action_informed_by_claim",
    }
)

#: Ruling 3 (2026-10-11): machine run/stage outcomes are evidence, not
#: knowledge. Each is published once per terminal event by
#: ``integrations/knowledge_registry.py`` (``integration_terminal_outcome``,
#: subject object_type ``integration_outcome``) and
#: ``research_tables/knowledge_publication.py`` (``research_stage_outcome``,
#: subject object_type ``research_outcome``). The claims stay stored and
#: citable; they are excluded from every knowledge population and count and
#: surfaced only as a bounded aggregate on the Sources read path.
#: ``research_context_fact`` and ``research_eligibility_verdict`` are real
#: knowledge and are deliberately absent.
OPERATIONAL_OUTCOME_CLAIM_TYPES: frozenset[str] = frozenset(
    {
        "integration_terminal_outcome",
        "research_stage_outcome",
    }
)

#: Single exclusion authority for graph, wiki, listing and count populations.
NON_KNOWLEDGE_CLAIM_TYPES: frozenset[str] = (
    EFFECT_RECORD_CLAIM_TYPES | OPERATIONAL_OUTCOME_CLAIM_TYPES
)

#: Object types that carry an action record when a payload lacks claim_type
#: (defensive mirror for fixture-shaped reads; the claim-type filter is the
#: primary admission rule on the real API).
EFFECT_RECORD_OBJECT_TYPES: frozenset[str] = frozenset(
    {
        "aria_action_outcome",
        "capability_action",
        "capability_invocation_receipt",
    }
)

#: Evidence source_type whose ``source_ref`` cites an effect ledger entry.
EFFECT_CITATION_SOURCE_TYPE = "effect_ledger"

#: Evidence ``source_ref`` prefix for an effect ledger citation: ``effect:<uuid>``.
EFFECT_CITATION_REF_PREFIX = "effect:"


def is_operational_outcome_claim_type(claim_type: str | None) -> bool:
    return str(claim_type or "").strip() in OPERATIONAL_OUTCOME_CLAIM_TYPES


def is_effect_record_claim_type(claim_type: str | None) -> bool:
    return str(claim_type or "").strip() in EFFECT_RECORD_CLAIM_TYPES


def is_effect_record_object_type(object_type: str | None) -> bool:
    return str(object_type or "").strip() in EFFECT_RECORD_OBJECT_TYPES


def effect_citation_ref(entry_id: uuid.UUID | str) -> str:
    """Canonical claim-side citation for one ledger entry."""
    return f"{EFFECT_CITATION_REF_PREFIX}{entry_id}"


def parse_effect_citation_ref(source_ref: str | None) -> uuid.UUID | None:
    text = str(source_ref or "").strip()
    if not text.startswith(EFFECT_CITATION_REF_PREFIX):
        return None
    try:
        return uuid.UUID(text[len(EFFECT_CITATION_REF_PREFIX) :])
    except (TypeError, ValueError):
        return None


def effect_entry_idempotency_key(observation_idempotency_key: str) -> str:
    """Child key: one ledger entry per observe_outcome idempotency identity."""
    return f"effect:{observation_idempotency_key}"


def record_effect_from_observation(
    *,
    organization_id: uuid.UUID | str,
    observation: KnowledgeOutcomeObservation,
    actor_ref: str,
    label: str,
    using: str,
) -> KnowledgeEffectLedgerEntry:
    """Record (idempotently) the ledger entry for one outcome observation.

    Called inside ``observe_outcome``'s existing atomic block and RLS bind, so
    the entry is exactly as durable and as tenant-scoped as its observation.
    ``label`` is the display text the caller already derives (see
    ``lifecycle._workspace_action_label``); this module never re-derives it.
    """

    payload: Mapping[str, Any] = (
        observation.payload if isinstance(observation.payload, Mapping) else {}
    )
    idempotency_key = effect_entry_idempotency_key(observation.idempotency_key)
    subject = observation.subject if isinstance(observation.subject, Mapping) else {}
    defaults = {
        "label": str(label or "")[:160],
        "effect": str(payload.get("effect") or ""),
        "status": str(payload.get("status") or ""),
        "mode": str(payload.get("mode") or ""),
        "actor_ref": str(actor_ref or "").strip()[:255],
        "receipt_ref": str(observation.action_receipt_ref or "").strip(),
        "context_receipt_ref": str(observation.context_receipt_ref or "").strip(),
        "subject_ref": str(subject.get("canonical_id") or observation.id),
        "occurred_at": observation.occurred_at,
        "payload": dict(payload),
        "payload_hash": observation.payload_hash,
    }
    manager = KnowledgeEffectLedgerEntry.objects.using(using)
    entry = manager.filter(
        organization_id=organization_id,
        idempotency_key=idempotency_key,
    ).first()
    if entry is not None:
        return entry
    try:
        with transaction.atomic(using=using):
            return manager.create(
                organization_id=organization_id,
                source_observation=observation,
                idempotency_key=idempotency_key,
                **defaults,
            )
    except IntegrityError:
        winner = manager.filter(
            organization_id=organization_id,
            idempotency_key=idempotency_key,
        ).first()
        if winner is None:
            raise
        return winner


def effect_entries_by_observation_ids(
    *,
    organization_id: uuid.UUID | str,
    observation_ids: Iterable[uuid.UUID],
    using: str,
) -> dict[uuid.UUID, KnowledgeEffectLedgerEntry]:
    """Org-scoped ledger rows for the given observations (RLS-safe read)."""

    wanted = {value for value in observation_ids if value is not None}
    if not wanted:
        return {}
    rows = KnowledgeEffectLedgerEntry.objects.using(using).filter(
        organization_id=organization_id,
        source_observation_id__in=wanted,
    )
    return {row.source_observation_id: row for row in rows}


def effect_entries_for_evidence(
    *,
    organization_id: uuid.UUID | str,
    evidence_rows: Iterable[Mapping[str, Any]],
    using: str,
) -> dict[str, KnowledgeEffectLedgerEntry]:
    """Resolve ``effect:<uuid>`` evidence citations to ledger entries.

    A claim cites an effect ledger entry as source via an evidence row with
    ``source_type == "effect_ledger"`` and ``source_ref == "effect:<entry-id>"``.
    Only the bound organization's entries resolve; a cross-org or unknown
    citation resolves to nothing rather than leaking.
    """

    cited: set[uuid.UUID] = set()
    for row in evidence_rows:
        if not isinstance(row, Mapping):
            continue
        if str(row.get("source_type") or "").strip() != EFFECT_CITATION_SOURCE_TYPE:
            continue
        parsed = parse_effect_citation_ref(row.get("source_ref"))
        if parsed is not None:
            cited.add(parsed)
    if not cited:
        return {}
    rows = KnowledgeEffectLedgerEntry.objects.using(using).filter(
        organization_id=organization_id,
        id__in=cited,
    )
    return {str(row.id): row for row in rows}


def effect_citation_row(entry: KnowledgeEffectLedgerEntry) -> dict[str, Any]:
    """The claim-lineage ``effect`` block: the claim's citation of the entry."""

    return {
        "entry_id": str(entry.id),
        "label": entry.label,
        "effect": entry.effect,
        "status": entry.status,
        "mode": entry.mode,
        "actor_ref": entry.actor_ref,
        "occurred_at": entry.occurred_at.isoformat(),
        "receipt_ref": entry.receipt_ref,
    }