"""Replayable candidate derivation compilation and comparison."""

from __future__ import annotations

import time
import uuid
from typing import TYPE_CHECKING, Any, Mapping

from django.core.exceptions import ValidationError
from django.db import transaction

from tenancy.connection_manager import current_tenant_db_alias

if TYPE_CHECKING:
    # Only annotations use this name. ``from __future__ import annotations``
    # keeps it a string at runtime. ``lifecycle`` re-exports this module's two
    # public functions, so a module-scope import here would close a cycle.
    from .lifecycle import CandidateCompiler

from .fact_interpretation import validate_claim_payload
from .models import (
    KnowledgeAccessReceipt,
    KnowledgeCandidate,
    KnowledgeEvidence,
    KnowledgeRevision,
    normalize_anchor_refs,
    normalize_context_dimensions,
)
from .services import (
    KnowledgeIdempotencyConflict,
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _normalize,
    _request_hash,
    _sha256,
    _validate_context,
)


def _manifest_for_candidate(
    *,
    compiler_key: str,
    compiler_version: str,
    compiler_kind: str,
    compiler_input: Mapping[str, Any],
    evidence_hash: str,
    output: Mapping[str, Any],
    result_hash: str,
    manifest: Mapping[str, Any] | None,
) -> dict[str, Any]:
    from .lifecycle import _DERIVATION_MANIFEST_KEYS

    supplied = dict(manifest or {})
    unknown = set(supplied) - _DERIVATION_MANIFEST_KEYS
    if unknown:
        raise KnowledgeServiceError(
            "derivation manifest contains unknown fields: "
            + ", ".join(sorted(unknown))
        )
    input_hash = _sha256(compiler_input)
    row = {
        "derivation_type": compiler_kind,
        "compiler_key": compiler_key,
        "compiler_version": compiler_version,
        "input_evidence_hash": evidence_hash,
        "input_hash": input_hash,
        "output_schema_version": "knowledge_candidate.v1",
        "run_receipt_ref": str(
            supplied.get("run_receipt_ref")
            or output.get("compiler_receipt_ref")
            or f"{compiler_kind}:{compiler_key}:{input_hash}"
        ),
        "result_hash": result_hash,
        **{
            key: str(value)
            for key, value in supplied.items()
            if key
            in {
                "tool_manifest_hash",
                "skill_manifest_hash",
                "model_ref",
                "prompt_ref",
            }
            and str(value or "").strip()
        },
    }
    for key in (
        "derivation_type",
        "compiler_key",
        "compiler_version",
        "input_evidence_hash",
        "input_hash",
        "output_schema_version",
        "run_receipt_ref",
        "result_hash",
    ):
        if str(supplied.get(key, row[key])) != str(row[key]):
            raise KnowledgeServiceError(f"derivation manifest {key} does not match runtime")
    if compiler_kind == "deep_agents":
        missing = [
            key
            for key in ("tool_manifest_hash", "skill_manifest_hash", "model_ref", "prompt_ref")
            if not row.get(key)
        ]
        if missing:
            raise KnowledgeServiceError(
                "deep_agents derivation manifest is incomplete: "
                + ", ".join(missing)
            )
    return row


def _refuse_wiki_article_source(
    context: KnowledgeRequestContext,
    *,
    source_revision_id: str | uuid.UUID,
) -> None:
    """Candidacy denylist: a wiki article is never a claim candidate.

    Without this guard the seam is wide open. ``platform_service_handlers``
    compiles ANY published revision into a claim candidate carrying that
    revision's intake id, and ``publish_accepted`` then activates it into
    resolved context. Because ``services.publish`` stamps a ``KnowledgeEvidence``
    row on every revision, a compiled article would pass the evidence audit like
    real prose and its intake identity would leak into ``resolve`` and Context
    Packs.

    An article is accepted wiki-locally at publish (``current_revision_id``) and
    must never enter ``KnowledgeCandidate``. Refusing here is what makes that
    structural rather than a promise.
    """
    from .models import KnowledgeObject
    from .wiki_articles import ARTICLE_OBJECT_TYPE, ARTICLE_PROVIDER_KEY

    raw_id = str(source_revision_id or "").strip()
    if not raw_id:
        return
    try:
        revision_pk = uuid.UUID(raw_id)
    except ValueError:
        return
    revision = (
        KnowledgeRevision.objects.filter(
            organization_id=context.organization_id,
            id=revision_pk,
        )
        .first()
    )
    if revision is None:
        return
    obj = (
        KnowledgeObject.objects.filter(
            organization_id=context.organization_id,
            id=revision.knowledge_object_id,
        )
        .first()
    )
    if obj is None:
        return
    if (
        str(obj.provider_key or "").strip() == ARTICLE_PROVIDER_KEY
        and str(obj.object_type or "").strip() == ARTICLE_OBJECT_TYPE
    ):
        raise KnowledgeServiceError(
            "wiki articles are authored knowledge and cannot become claim "
            "candidates; use the article acceptance flow "
            "(organization_knowledge.article_acceptance) instead of compile_candidate"
        )


def compile_candidate(
    context: KnowledgeRequestContext,
    *,
    source_revision_id: str | uuid.UUID,
    compiler_key: str,
    compiler_version: str,
    compiler_kind: str,
    compiler: CandidateCompiler | Any,
    idempotency_key: str,
    derivation_manifest: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile a closed-schema candidate without granting activation authority."""

    from .lifecycle import (
        _CANDIDATE_KEYS,
        _EPISTEMIC_CLASSES,
        _candidate_hash_material,
        _existing_replay,
        _record_result,
        _with_receipt,
    )

    _validate_context(context, write=True)
    compiler_key = _normalize(compiler_key, "compiler_key", max_length=120)
    compiler_version = _normalize(compiler_version, "compiler_version", max_length=40)
    compiler_kind = _normalize(compiler_kind, "compiler_kind", max_length=40)
    if compiler_kind not in {"deterministic", "deep_agents"}:
        raise KnowledgeServiceError("compiler_kind must be deterministic or deep_agents")
    idempotency_key = _normalize(idempotency_key, "idempotency_key", max_length=255)
    try:
        source_uuid = uuid.UUID(str(source_revision_id))
    except (TypeError, ValueError) as exc:
        raise KnowledgeNotFound("source revision not found") from exc
    request_hash = _request_hash(
        "compile_candidate",
        str(source_uuid),
        compiler_key,
        compiler_version,
        compiler_kind,
        idempotency_key,
        dict(derivation_manifest or {}),
    )
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        # The denylist reads KnowledgeRevision and KnowledgeObject, so it runs
        # INSIDE the bound atomic.  Issued before the bind it matched zero rows
        # under a role without BYPASSRLS and refused nothing, silently.
        _refuse_wiki_article_source(context, source_revision_id=source_revision_id)
        replay = _existing_replay(
            context, operation="compile_candidate", request_hash=request_hash
        )
        if replay is not None:
            return _with_receipt(*replay)
        previous = KnowledgeCandidate.all_objects.filter(
            organization_id=context.organization_id,
            idempotency_key=idempotency_key,
        ).first()
        if previous is not None:
            if previous.request_hash != request_hash:
                raise KnowledgeIdempotencyConflict("candidate idempotency mismatch")
            result = {
                "candidate_id": str(previous.id),
                "candidate_hash": previous.candidate_hash,
                "evidence_hash": previous.evidence_hash,
                "derivation_hash": previous.derivation_hash,
                "activates_knowledge": False,
            }
            row = _record_result(
                context,
                operation="compile_candidate",
                request_hash=request_hash,
                result=result,
                started=started,
                object_count=1,
            )
            return _with_receipt(result, row)
        source = KnowledgeRevision.all_objects.filter(
            organization_id=context.organization_id,
            id=source_uuid,
        ).first()
        if source is None:
            raise KnowledgeNotFound("source revision not found")
        evidence = list(
            KnowledgeEvidence.all_objects.filter(
                organization_id=context.organization_id,
                revision_id=source.id,
            )
            .order_by("observed_at", "id")
            .values("id", "source_type", "source_ref", "observed_at", "locator")
        )
        compiler_input = {
            "schema_version": "knowledge_candidate.v1",
            "source_revision_id": str(source.id),
            "object_type": source.knowledge_object.object_type,
            "source_ref": source.knowledge_object.source_ref,
            "payload": source.payload,
            "evidence": [
                {
                    **row,
                    "id": str(row["id"]),
                    "observed_at": row["observed_at"].isoformat(),
                }
                for row in evidence
            ],
        }
        output = (
            compiler.compile(compiler_input)
            if hasattr(compiler, "compile")
            else compiler(compiler_input)
        )
        if not isinstance(output, Mapping):
            raise KnowledgeServiceError("candidate compiler must return an object")
        unknown = set(output) - _CANDIDATE_KEYS
        if unknown:
            raise KnowledgeServiceError(
                "candidate compiler returned authority-bearing or unknown fields: "
                + ", ".join(sorted(unknown))
            )
        claim_type = _normalize(output.get("claim_type"), "claim_type", max_length=120)
        subject_ref = _normalize(
            output.get("subject_ref"), "subject_ref", max_length=512
        )
        try:
            anchor_refs = normalize_anchor_refs(output.get("anchor_refs", []))
        except ValidationError as exc:
            raise KnowledgeServiceError("candidate anchor_refs are invalid") from exc
        payload = output.get("payload")
        if not isinstance(payload, Mapping):
            raise KnowledgeServiceError("candidate payload must be an object")
        validate_claim_payload(payload, claim_type=claim_type)
        try:
            context_dimensions = normalize_context_dimensions(
                output.get("context_dimensions", {})
            )
        except ValidationError as exc:
            raise KnowledgeServiceError("candidate context dimensions are invalid") from exc
        epistemic_class = _normalize(
            output.get("epistemic_class", "observed"),
            "epistemic_class",
            max_length=40,
        )
        if epistemic_class not in _EPISTEMIC_CLASSES:
            raise KnowledgeServiceError("unsupported epistemic_class")
        derivation = output.get("derivation", {})
        if not isinstance(derivation, Mapping):
            raise KnowledgeServiceError("candidate derivation must be an object")
        evidence_hash = _sha256(compiler_input["evidence"])
        payload_hash = _sha256(payload)
        derivation_hash = _sha256(
            {
                "compiler_key": compiler_key,
                "compiler_version": compiler_version,
                "compiler_kind": compiler_kind,
                "source_revision_id": str(source.id),
                "input_hash": _sha256(compiler_input),
                "derivation": derivation,
            }
        )
        candidate_hash = _sha256(
            _candidate_hash_material(
                claim_type=claim_type,
                subject_ref=subject_ref,
                anchor_refs=anchor_refs,
                context_dimensions=context_dimensions,
                payload_hash=payload_hash,
                evidence_hash=evidence_hash,
                derivation_hash=derivation_hash,
                epistemic_class=epistemic_class,
            )
        )
        manifest = _manifest_for_candidate(
            compiler_key=compiler_key,
            compiler_version=compiler_version,
            compiler_kind=compiler_kind,
            compiler_input=compiler_input,
            evidence_hash=evidence_hash,
            output=output,
            result_hash=candidate_hash,
            manifest=derivation_manifest,
        )
        candidate = KnowledgeCandidate.all_objects.create(
            organization_id=context.organization_id,
            source_revision=source,
            claim_type=claim_type,
            subject_ref=subject_ref,
            anchor_refs=anchor_refs,
            context_dimensions=context_dimensions,
            epistemic_class=epistemic_class,
            payload=dict(payload),
            payload_hash=payload_hash,
            evidence_hash=evidence_hash,
            candidate_hash=candidate_hash,
            derivation_hash=derivation_hash,
            compiler_key=compiler_key,
            compiler_version=compiler_version,
            compiler_kind=compiler_kind,
            compiler_receipt_ref=str(output.get("compiler_receipt_ref") or "").strip(),
            derivation=dict(derivation),
            derivation_manifest=manifest,
            derivation_manifest_hash=_sha256(manifest),
            request_hash=request_hash,
            idempotency_key=idempotency_key,
        )
        result = {
            "candidate_id": str(candidate.id),
            "candidate_hash": candidate.candidate_hash,
            "evidence_hash": candidate.evidence_hash,
            "derivation_hash": candidate.derivation_hash,
            "activates_knowledge": False,
        }
        row = _record_result(
            context,
            operation="compile_candidate",
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=1,
        )
    return _with_receipt(result, row)


def replay_candidate_derivation(
    context: KnowledgeRequestContext,
    *,
    candidate_id: str | uuid.UUID,
    compiler: CandidateCompiler | Any,
) -> dict[str, Any]:
    """Replay one stored derivation and compare every persisted integrity hash."""

    from .lifecycle import (
        _CANDIDATE_KEYS,
        _candidate_hash_material,
        _existing_replay,
        _record_result,
        _with_receipt,
    )

    _validate_context(context, write=False)
    try:
        candidate_uuid = uuid.UUID(str(candidate_id))
    except (TypeError, ValueError) as exc:
        raise KnowledgeNotFound("candidate not found") from exc
    request_hash = _request_hash("replay_candidate_derivation", str(candidate_uuid))
    started = time.monotonic()
    knowledge_alias = current_tenant_db_alias()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        replay = _existing_replay(
            context,
            operation="replay_candidate_derivation",
            request_hash=request_hash,
        )
        if replay is not None:
            return _with_receipt(*replay)
        candidate = KnowledgeCandidate.all_objects.select_related(
            "source_revision", "source_revision__knowledge_object"
        ).filter(
            organization_id=context.organization_id,
            id=candidate_uuid,
        ).first()
        if candidate is None:
            raise KnowledgeNotFound("candidate not found")
        source = candidate.source_revision
        evidence = list(
            KnowledgeEvidence.all_objects.filter(
                organization_id=context.organization_id,
                revision_id=source.id,
            )
            .order_by("observed_at", "id")
            .values("id", "source_type", "source_ref", "observed_at", "locator")
        )
        compiler_input = {
            "schema_version": "knowledge_candidate.v1",
            "source_revision_id": str(source.id),
            "object_type": source.knowledge_object.object_type,
            "source_ref": source.knowledge_object.source_ref,
            "payload": source.payload,
            "evidence": [
                {
                    **item,
                    "id": str(item["id"]),
                    "observed_at": item["observed_at"].isoformat(),
                }
                for item in evidence
            ],
        }
        output = (
            compiler.compile(compiler_input)
            if hasattr(compiler, "compile")
            else compiler(compiler_input)
        )
        if not isinstance(output, Mapping) or set(output) - _CANDIDATE_KEYS:
            raise KnowledgeServiceError("candidate replay returned an invalid object")
        payload = output.get("payload")
        derivation = output.get("derivation", {})
        try:
            anchor_refs = normalize_anchor_refs(output.get("anchor_refs", []))
            context_dimensions = normalize_context_dimensions(
                output.get("context_dimensions", {})
            )
        except ValidationError as exc:
            raise KnowledgeServiceError("candidate replay dimensions are invalid") from exc
        replayed = {
            "payload_hash": _sha256(payload),
            "evidence_hash": _sha256(compiler_input["evidence"]),
            "derivation_hash": _sha256(
                {
                    "compiler_key": candidate.compiler_key,
                    "compiler_version": candidate.compiler_version,
                    "compiler_kind": candidate.compiler_kind,
                    "source_revision_id": str(source.id),
                    "input_hash": _sha256(compiler_input),
                    "derivation": derivation,
                }
            ),
        }
        replayed["candidate_hash"] = _sha256(
            _candidate_hash_material(
                claim_type=str(output.get("claim_type") or "").strip(),
                subject_ref=str(output.get("subject_ref") or "").strip(),
                anchor_refs=anchor_refs,
                context_dimensions=context_dimensions,
                payload_hash=replayed["payload_hash"],
                evidence_hash=replayed["evidence_hash"],
                derivation_hash=replayed["derivation_hash"],
                epistemic_class=str(
                    output.get("epistemic_class", "observed")
                ).strip(),
            )
        )
        checks = {
            key: getattr(candidate, key) == value
            for key, value in replayed.items()
        }
        checks["context_dimensions"] = candidate.context_dimensions == context_dimensions
        checks["anchor_refs"] = candidate.anchor_refs == anchor_refs
        replay_manifest = {
            **candidate.derivation_manifest,
            "result_hash": replayed["candidate_hash"],
        }
        manifest = _manifest_for_candidate(
            compiler_key=candidate.compiler_key,
            compiler_version=candidate.compiler_version,
            compiler_kind=candidate.compiler_kind,
            compiler_input=compiler_input,
            evidence_hash=replayed["evidence_hash"],
            output=output,
            result_hash=replayed["candidate_hash"],
            manifest=replay_manifest,
        )
        checks["derivation_manifest_hash"] = (
            candidate.derivation_manifest_hash == _sha256(manifest)
        )
        result = {
            "candidate_id": str(candidate.id),
            "status": "matched" if all(checks.values()) else "mismatch",
            "checks": checks,
            "stored_manifest_hash": candidate.derivation_manifest_hash,
            "replayed_manifest_hash": _sha256(manifest),
        }
        row = _record_result(
            context,
            operation="replay_candidate_derivation",
            request_hash=request_hash,
            result=result,
            started=started,
            status=(
                KnowledgeAccessReceipt.Status.SUCCEEDED
                if all(checks.values())
                else KnowledgeAccessReceipt.Status.FAILED
            ),
            object_count=1,
        )
    return _with_receipt(result, row)



__all__ = ["compile_candidate", "replay_candidate_derivation"]
