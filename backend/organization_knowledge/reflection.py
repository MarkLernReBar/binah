"""Bounded, non-activating reflection inputs and model-output validation.

V1 starts with accepted organizational claims. Raw intake, private conversations,
and reflection output are not inputs. This prevents unreviewed evidence and
recursive model-generated claims from becoming corroboration.
"""

from __future__ import annotations

import time
import json
from datetime import datetime, timedelta
from typing import Mapping

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias

from .fact_interpretation import interpret_claim_payload
from .identity_access import _authorized_projections
from .lifecycle import _existing_replay, _record_result, _with_receipt
from .models import AcceptedKnowledgeInvalidation, AcceptedKnowledgeRevision
from .reflection_contract import ReflectionFinding
from .services import (
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _request_hash,
    _sha256,
    _validate_context,
)

REFLECTION_COMPILER = "organization_knowledge_reflection"
MAX_INPUTS = 100
MAX_INPUT_CHARACTERS = 64_000


def _eligible_inputs(context, as_of):
    authorized = _authorized_projections(context).filter(
        organization_id=context.organization_id,
        status="active",
    )
    return (
        AcceptedKnowledgeRevision.all_objects.filter(
            organization_id=context.organization_id,
            projection_id__in=authorized.values("id"),
            id=F("projection__current_revision_id"),
            as_of__gte=as_of - timedelta(days=7),
            as_of__lte=as_of,
            effective_at__lte=as_of,
            candidate__source_revision__knowledge_object__status="active",
            candidate__source_revision_id=F(
                "candidate__source_revision__knowledge_object__current_revision_id"
            ),
        )
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=timezone.now()))
        .filter(
            Q(candidate__source_revision__knowledge_object__retention_until__isnull=True)
            | Q(candidate__source_revision__knowledge_object__retention_until__gt=timezone.now())
        )
        .exclude(candidate__compiler_key=REFLECTION_COMPILER)
        .exclude(
            id__in=AcceptedKnowledgeInvalidation.all_objects.filter(
                organization_id=context.organization_id,
            ).values("revision_id")
        )
        .select_related("projection", "candidate__source_revision")
    )


def read_reflection_window(context: KnowledgeRequestContext, *, as_of: datetime) -> dict:
    """Pin at most 100 accepted inputs; replay rechecks every pinned dependency."""
    _validate_context(context, write=False)
    if not isinstance(as_of, datetime) or timezone.is_naive(as_of) or as_of > timezone.now():
        raise KnowledgeServiceError("reflection as_of must be aware and not in the future")
    started = time.monotonic()
    request_hash = _request_hash("reflection_window.v1", as_of.isoformat())
    with transaction.atomic(using=current_tenant_db_alias()):
        _bind_database_scope(context, using=current_tenant_db_alias())
        replay = _existing_replay(
            context,
            operation="reflection_window",
            request_hash=request_hash,
            bind_access_grants=True,
        )
        eligible = _eligible_inputs(context, as_of)
        if replay is not None:
            result, receipt = replay
            pinned = {item["id"]: item["candidate_hash"] for item in result["inputs"]}
            current = dict(eligible.filter(id__in=pinned).values_list("id", "candidate_hash"))
            if {str(key): value for key, value in current.items()} != pinned:
                raise KnowledgeServiceError("reflection inputs changed or are no longer accessible")
            return _with_receipt(result, receipt)
        inputs, seen_sources, seen_contents = [], set(), set()
        used_characters = 0
        truncated = False
        # ponytail: scan at most 101 rows per window; explicit truncation instead
        # of an unbounded deduplication scan. Add paged continuation if needed.
        for index, revision in enumerate(eligible.order_by("-as_of", "id")[: MAX_INPUTS + 1]):
            if index == MAX_INPUTS:
                truncated = True
                break
            source = revision.candidate.source_revision
            if source.id in seen_sources or source.content_hash in seen_contents:
                continue
            payload = revision.payload if isinstance(revision.payload, Mapping) else {}
            text = str(payload.get("text") or "").strip()
            # A registered fact family carries no ``text``; its typed predicate,
            # value, unit and pinned definition become the model-visible input so
            # historical accepted revisions still feed reflection.
            interpretation = interpret_claim_payload(
                payload, claim_type=revision.claim_type
            )
            if not text and interpretation is not None:
                text = interpretation["statement"]
            if not text:
                continue
            item = {
                "id": str(revision.id),
                "candidate_hash": revision.candidate_hash,
                "source_revision_id": str(source.id),
                "source_hash": source.content_hash,
                "text": text,
                "as_of": revision.as_of.isoformat(),
                "anchor_refs": revision.anchor_refs,
                "context_dimensions": revision.context_dimensions,
            }
            if interpretation is not None:
                item["interpretation"] = interpretation
            size = len(json.dumps(item, ensure_ascii=True))
            if used_characters + size > MAX_INPUT_CHARACTERS:
                truncated = True
                break
            seen_sources.add(source.id)
            seen_contents.add(source.content_hash)
            used_characters += size
            inputs.append(item)
        result = {
            "schema_version": "reflection_window.v1",
            "as_of": as_of.isoformat(),
            "window_start": (as_of - timedelta(days=7)).isoformat(),
            "inputs": inputs,
            "input_hash": _sha256(inputs),
            "coverage": {
                "selected_inputs": len(inputs),
                "truncated": truncated,
                "unknowns": [
                    "Only authorized, current accepted claims are included; raw and private sources are excluded."
                ],
            },
            "activates_knowledge": False,
        }
        receipt = _record_result(
            context,
            operation="reflection_window",
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=len(inputs),
        )
        return _with_receipt(result, receipt)


def validate_finding(value: dict, *, window: dict) -> dict:
    """Bind all references to the pinned window; recurrence is computed, not guessed."""
    finding = ReflectionFinding.model_validate(value)
    inputs = {item["id"]: item for item in window["inputs"]}
    refs = finding.supporting_input_ids + finding.opposing_input_ids
    if not set(refs) <= inputs.keys():
        raise KnowledgeServiceError("finding references an input outside its window")
    return {
        **finding.model_dump(),
        "as_of": window["as_of"],
        "input_hash": window["input_hash"],
        "supporting_input_count": len(finding.supporting_input_ids),
        "opposing_input_count": len(finding.opposing_input_ids),
        "coverage": window["coverage"],
        "activates_knowledge": False,
    }


def propose_reflection(context, *, window, finding, derivation_manifest, idempotency_key):
    """Persist a reviewed-later candidate and its exact original input links atomically."""
    from .derivation import compile_candidate
    from .models import KnowledgeCandidateInput

    _validate_context(context, write=True)
    validated = validate_finding(finding, window=window)
    references = finding["supporting_input_ids"] + finding["opposing_input_ids"]
    as_of = datetime.fromisoformat(window["as_of"])
    with transaction.atomic(using=current_tenant_db_alias()):
        _bind_database_scope(context, using=current_tenant_db_alias())
        from .models import KnowledgeAccessReceipt

        receipt = KnowledgeAccessReceipt.all_objects.filter(
            organization_id=context.organization_id,
            operation="reflection_window",
            id=(window.get("receipt") or {}).get("receipt_id"),
            actor_id=context.actor_id,
        ).first()
        payload = {key: value for key, value in window.items() if key != "receipt"}
        if receipt is None or receipt.result_hash != _sha256(payload):
            raise KnowledgeServiceError("reflection requires an intact window receipt")
        current = {
            str(row.id): row for row in _eligible_inputs(context, as_of).filter(id__in=references)
        }
        pinned = {row["id"]: row for row in window["inputs"]}
        if len(current) != len(references) or any(
            row.candidate_hash != pinned[key]["candidate_hash"] for key, row in current.items()
        ):
            raise KnowledgeServiceError("reflection inputs changed before proposal")
        inputs = [
            dict(
                accepted_revision_id=key,
                role="supporting" if key in finding["supporting_input_ids"] else "opposing",
                integrity_hash=current[key].candidate_hash,
            )
            for key in references
        ]
        anchors = sorted({anchor for row in current.values() for anchor in row.anchor_refs})
        dimensions = {}
        for row in current.values():
            for key, values in row.context_dimensions.items():
                dimensions.setdefault(key, set()).update(values)
        if (
            len(anchors) > 50
            or len(dimensions) > 32
            or any(len(values) > 50 for values in dimensions.values())
        ):
            raise KnowledgeServiceError("reflection scope exceeds the publication budget")
        dimensions = {key: sorted(values) for key, values in dimensions.items()}
        first = current[references[0]]
        result = compile_candidate(
            context,
            source_revision_id=first.candidate.source_revision_id,
            compiler_key=REFLECTION_COMPILER,
            compiler_version="v1",
            compiler_kind="deep_agents",
            compiler=lambda _: {
                "claim_type": "reflection_finding",
                "subject_ref": f"reflection:{idempotency_key}",
                "payload": {**validated, "text": finding["statement"]},
                "anchor_refs": anchors,
                "context_dimensions": dimensions,
                "epistemic_class": "derived",
                "derivation": {"reflection_inputs": inputs, "window_hash": window["input_hash"]},
            },
            derivation_manifest=derivation_manifest,
            idempotency_key=idempotency_key,
        )
        existing = list(
            KnowledgeCandidateInput.all_objects.filter(
                organization_id=context.organization_id,
                candidate_id=result["candidate_id"],
            )
            .order_by("position")
            .values("accepted_revision_id", "role", "integrity_hash")
        )
        if existing:
            if [
                {**item, "accepted_revision_id": str(item["accepted_revision_id"])}
                for item in existing
            ] != inputs:
                raise KnowledgeServiceError("reflection replay input mismatch")
        else:
            for position, item in enumerate(inputs):
                KnowledgeCandidateInput.all_objects.create(
                    organization_id=context.organization_id,
                    candidate_id=result["candidate_id"],
                    position=position,
                    **item,
                )
        return result


def register_reflection_contracts():
    from .registries import (
        AcceptanceAuthorityContract,
        AcceptedPublisherContract,
        ClaimTypeContract,
        RegistryContribution,
        knowledge_registry,
    )

    knowledge_registry.register(
        RegistryContribution(
            claim_types=(
                ClaimTypeContract("reflection_finding", "v1", "low", "organization_knowledge"),
            ),
            authorities=(
                AcceptanceAuthorityContract(
                    "reflection_human_review",
                    "v1",
                    "human",
                    "organization_knowledge",
                    ("reflection_finding",),
                ),
            ),
            publishers=(
                AcceptedPublisherContract(
                    "reflection_publisher",
                    "v1",
                    "organization_knowledge",
                    ("reflection_finding",),
                    ("reflection_human_review",),
                    "v1",
                ),
            ),
        )
    )
