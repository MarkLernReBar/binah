"""Outward registration adapters for Organization Knowledge read interfaces."""

from __future__ import annotations

import re
import time
import uuid
from dataclasses import replace
from datetime import datetime
from typing import Any, Mapping

from django.db import transaction
from django.utils.dateparse import parse_datetime

from command_center.capabilities import CapabilityAccessDenied, capability_invoke
from task_outbox.contracts import CallContext, UserPrincipal
from tenancy.connection_manager import current_tenant_db_alias

from .access_grants import effective_access_grants
from .fact_interpretation import validate_relationship_item
from .lifecycle import (
    _existing_replay,
    _record_result,
    _with_receipt,
    compile_candidate,
    evidence_accepted,
    expand,
    observe_outcome,
    operational_context,
    publish_accepted,
    resolve_accepted,
    resolve_identity_projection,
    resolve_order_anchor_from_crm_deal,
    retract_accepted,
    revise_identity_projection,
)
from .models import (
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRelationship,
    AcceptedKnowledgeRevision,
    KnowledgeCandidate,
)
from .registries import OrganizationRegistryConfiguration, knowledge_registry
from .services import (
    KnowledgeRequestContext,
    READ_PERMISSION,
    WRITE_PERMISSION,
    _bind_database_scope,
    _sha256,
    delete as delete_knowledge,
    publish as publish_knowledge,
    receipt as read_receipt,
)


def _knowledge_context(
    platform_context: Any,
    *,
    write: bool = False,
) -> KnowledgeRequestContext:
    """Translate only server-issued gateway context; request JSON is ignored."""

    explicit_grants = tuple(
        platform_context.context_binding.get(
            "knowledge_access_grants",
            platform_context.context_binding.get("access_grants", ()),
        )
    )
    return KnowledgeRequestContext._build(
        organization=platform_context.organization,
        actor_id=(
            getattr(platform_context.actor, "pk", None)
            or getattr(platform_context.actor, "id", None)
            or "platform-service"
        ),
        permission_scope=(
            *platform_context.permission_scope,
            WRITE_PERMISSION if write else READ_PERMISSION,
        ),
        purpose=platform_context.purpose,
        request_id=platform_context.request_id,
        access_grants=effective_access_grants(
            organization=platform_context.organization,
            actor=platform_context.actor,
            explicit_system_grants=explicit_grants,
        ),
    )


def _datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    parsed = parse_datetime(str(value))
    if parsed is None:
        raise ValueError("as_of must be an ISO 8601 date-time")
    return parsed


def _registry_configuration(platform_context: Any) -> OrganizationRegistryConfiguration:
    """Pin the exact loaded registry versions for this organization."""

    keys = {
        *knowledge_registry.providers,
        *knowledge_registry.publishers,
        *knowledge_registry.authorities,
        *knowledge_registry.observers,
    }
    versions = {
        key: contract.version
        for collection in (
            knowledge_registry.providers,
            knowledge_registry.publishers,
            knowledge_registry.authorities,
            knowledge_registry.observers,
        )
        for key, contract in collection.items()
    }
    return OrganizationRegistryConfiguration(
        organization_id=str(platform_context.organization.id),
        provider_keys=tuple(sorted(knowledge_registry.providers)),
        publisher_keys=tuple(sorted(knowledge_registry.publishers)),
        authority_keys=tuple(sorted(knowledge_registry.authorities)),
        observer_keys=tuple(sorted(knowledge_registry.observers)),
        version_pins=tuple((key, versions[key]) for key in sorted(keys)),
    )


def _resolve(platform_context: Any, request: Mapping[str, Any]) -> Mapping[str, Any]:
    return resolve_accepted(
        _knowledge_context(platform_context),
        query=request["query"],
        object_types=request["object_types"],
        limit=request["limit"],
    )


def _expand(platform_context: Any, request: Mapping[str, Any]) -> Mapping[str, Any]:
    return expand(
        _knowledge_context(platform_context),
        projection_id=request["object_id"],
        relationship_types=request["relationship_types"],
        max_depth=request["max_depth"],
        max_objects=request["max_objects"],
    )


def _prepare_context(
    platform_context: Any,
    request: Mapping[str, Any],
) -> Mapping[str, Any]:
    profile_binding = dict(platform_context.context_binding or {})
    profile_budgets = dict(platform_context.budgets or {})
    requested_budgets = dict(request["budgets"])
    budgets = {
        key: min(profile_budgets[key], value)
        if key in profile_budgets
        else value
        for key, value in requested_budgets.items()
    }
    result = operational_context(
        _knowledge_context(platform_context),
        question=request["question"],
        query=request.get("query", ""),
        account_competitor=request.get("account_competitor"),
        question_class=request["question_class"],
        anchors=request["anchors"],
        freshness_policy=request["freshness_policy"],
        budgets=budgets,
        context_profile_ref=(
            platform_context.context_profile_key
            or request.get("context_profile_ref")
            or "default"
        ),
        context_profile_revision=(
            str(platform_context.context_profile_revision or "")
            or request.get("context_profile_revision")
            or "1"
        ),
        evidence_policy=(
            {
                "policy_key": "accepted_only",
                "policy_version": "v1",
                "allowed_epistemic_classes": [
                    "observed",
                    "asserted",
                    "derived",
                ],
            }
            if profile_binding.get("evidence_policy", {}).get("accepted_only") is True
            else request.get(
                "evidence_policy",
                {
                    "policy_key": "accepted_only",
                    "policy_version": "v1",
                    "allowed_epistemic_classes": [
                        "observed",
                        "asserted",
                        "derived",
                    ],
                },
            )
        ),
        time_horizon=request.get("time_horizon", {}),
        selection_lens=profile_binding.get("selection_lens"),
        consumer_surface=platform_context.consumer_surface,
        intent=platform_context.intent or request.get("consumer_intent"),
        as_of=_datetime(request.get("as_of")),
    )
    return _attach_qtc_module_readback(platform_context, request, result)


def _attach_qtc_module_readback(
    platform_context: Any,
    request: Mapping[str, Any],
    result: Mapping[str, Any],
) -> Mapping[str, Any]:
    """Attach a real Quotes capability receipt to bounded QTC operational reads.

    Organization Knowledge remains the accepted-context authority. Current
    module state and population truth enter only through the canonical
    capability door, and a population of 100 is conservatively marked
    truncated because the generated Quotes read is bounded to 100 rows.
    """

    question_class = str(request.get("question_class") or "").strip()
    anchors = [row for row in request.get("anchors") or [] if isinstance(row, Mapping)]
    if (
        question_class not in {"current_state", "cohort"}
        or not anchors
        or any(str(row.get("object_type") or "") != "order" for row in anchors)
    ):
        return result

    selected_crm_deal_ids: set[str] = set()
    for anchor in anchors:
        for external_id in anchor.get("external_ids") or []:
            if not isinstance(external_id, Mapping):
                continue
            if str(external_id.get("authority") or "").strip() != "qtc_order_domain_authority":
                continue
            qualified_id = str(external_id.get("external_id") or "").strip()
            prefix = "crm_deal_id:"
            if qualified_id.startswith(prefix) and qualified_id[len(prefix) :]:
                crm_deal_id = qualified_id[len(prefix) :]
                resolved = resolve_order_anchor_from_crm_deal(
                    _knowledge_context(platform_context),
                    crm_deal_id=crm_deal_id,
                )
                if resolved and resolved["canonical_id"] == anchor.get("canonical_id"):
                    selected_crm_deal_ids.add(crm_deal_id)
    actor_id = getattr(platform_context.actor, "pk", None) or getattr(
        platform_context.actor, "id", None
    )
    if actor_id is None:
        return result
    try:
        outcome = capability_invoke(
            CallContext(
                org_id=platform_context.organization.id,
                principal=UserPrincipal(subject=str(actor_id)),
            ),
            "quotes.quotes_records.read",
            {
                "entity": "quote",
                **(
                    {"crm_deal_ids": sorted(selected_crm_deal_ids)}
                    if question_class == "current_state"
                    else {}
                ),
            },
        )
    except CapabilityAccessDenied as exc:
        denied = dict(result)
        denied["status"] = "denied"
        denied["unknowns"] = [
            *list(result.get("unknowns") or []),
            "The authoritative Quote-to-Cash read is not available for your account.",
        ]
        failed_receipt = getattr(exc, "capability_receipt", None)
        if isinstance(failed_receipt, Mapping):
            denied["module_read_receipts"] = [_module_receipt_projection(failed_receipt)]
        return denied

    rows = [row for row in outcome.result.get("results") or [] if isinstance(row, Mapping)]
    truncated = len(rows) >= 100
    if question_class == "current_state":
        eligible_rows = [
            row
            for row in rows
            if str(row.get("crm_deal_id") or "").strip() in selected_crm_deal_ids
        ]
    else:
        eligible_rows = rows
    receipt = outcome.receipt.to_payload()
    augmented = dict(result)
    augmented["module_read_receipts"] = [_module_receipt_projection(receipt)]
    augmented["population"] = {
        "matched_count": len(eligible_rows),
        "coverage_denominator": len(eligible_rows),
        "eligible_count": len(eligible_rows),
        "aggregate_authority": "Quotes module",
        "as_of": str(result.get("as_of") or ""),
        "receipt_id": str(receipt["receipt_id"]),
        "truncated": truncated,
    }
    if truncated:
        augmented["status"] = "truncated"
        augmented["unknowns"] = [
            *list(result.get("unknowns") or []),
            "The Quote-to-Cash population reached the configured read limit.",
        ]
    if question_class == "cohort":
        # Quote lifecycle status cannot establish provisioning or invoice state.
        augmented["population"] = {**result["population"], "aggregate_authority": "Knowledge coverage"}
        if augmented.get("status") not in {"denied", "truncated", "needs_live_readback"}:
            augmented["status"] = "partial"
        augmented["unknowns"] = [
            *list(augmented.get("unknowns") or []),
            "Quotes do not contain the provisioning and invoice state needed to count signed orders that have not been billed.",
        ]
    return augmented


def _module_receipt_projection(receipt: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "receipt_id": str(receipt.get("receipt_id") or ""),
        "action_key": str(receipt.get("action_key") or ""),
        "status": str(receipt.get("status") or "failed"),
        "result_hash": str(receipt.get("result_hash") or ""),
    }


def _evidence(platform_context: Any, request: Mapping[str, Any]) -> Mapping[str, Any]:
    result = evidence_accepted(
        _knowledge_context(platform_context),
        claim_id=request["claim_id"],
    )
    return {
        "claim_id": result["claim_id"],
        "evidence": result["evidence"],
        "receipt": result["receipt"],
    }


def _receipt(platform_context: Any, request: Mapping[str, Any]) -> Mapping[str, Any]:
    result = read_receipt(
        _knowledge_context(platform_context),
        receipt_id=request["receipt_id"],
    )
    return {
        key: result[key]
        for key in (
            "receipt_id",
            "operation",
            "status",
            "object_count",
            "latency_ms",
            "created_at",
        )
    } | {
        key: result[key]
        for key in ("token_count", "cost_usd")
        if result[key] is not None
    }


def _publisher_key(surface: str, claim_type: str) -> str:
    direct = knowledge_registry.publishers.get(str(surface).strip().lower())
    if direct is not None and claim_type in direct.claim_types:
        return direct.key
    matches = [
        row.key
        for row in knowledge_registry.publishers.values()
        if row.owner_surface == str(surface).strip().lower()
        and claim_type in row.claim_types
    ]
    if len(matches) != 1:
        raise ValueError("publisher surface does not resolve to one registered route")
    return matches[0]


class _DeclaredCandidateCompiler:
    """Return only the non-authoritative fields declared by the caller."""

    def __init__(self, candidate: Mapping[str, Any]) -> None:
        self._candidate = dict(candidate)

    def compile(self, _request: Mapping[str, Any]) -> Mapping[str, Any]:
        return {
            key: self._candidate[key]
            for key in (
                "claim_type",
                "subject_ref",
                "anchor_refs",
                "context_dimensions",
                "payload",
                "epistemic_class",
                "compiler_receipt_ref",
                "derivation",
            )
            if key in self._candidate
        }


def _publish(platform_context: Any, request: Mapping[str, Any]) -> Mapping[str, Any]:
    """Persist non-active intake and an optional deterministic candidate."""

    context = _knowledge_context(platform_context, write=True)
    request_hash = _sha256({"operation": "platform_publish", "request": request})
    knowledge_alias = current_tenant_db_alias()
    # THIS ENTRY POINT BINDS ITSELF.  ``_existing_replay`` reads
    # KnowledgeAccessReceipt, and the routed request atomic does not cover every
    # consumer of this handler.  Unbound, that read matches zero rows under a
    # role without BYPASSRLS and every retry looks like a first call.
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        replay = _existing_replay(
            context,
            operation="platform_publish",
            request_hash=request_hash,
        )
        if replay is not None:
            return _with_receipt(*replay)

        started = time.monotonic()
        intake_context = replace(
            context,
            request_id=f"intake:{_sha256({'request_id': context.request_id})}",
        )
        intake = publish_knowledge(
            intake_context,
            provider_key=request["provider_key"],
            object_type=request["object_type"],
            source_ref=request["source_ref"],
            payload=request["payload"],
            observed_at=_datetime(request["observed_at"]),
            idempotency_key=request["idempotency_key"],
            retention_until=_datetime(request.get("retention_until")),
        )
        result = {
            "knowledge_object_id": intake["knowledge_object_id"],
            "revision_id": intake["revision_id"],
        }
        candidate = request.get("candidate")
        if candidate is not None:
            candidate_context = replace(
                context,
                request_id=f"candidate:{_sha256({'request_id': context.request_id})}",
            )
            compiled = compile_candidate(
                candidate_context,
                source_revision_id=intake["revision_id"],
                compiler_key=candidate["compiler_key"],
                compiler_version=candidate["compiler_version"],
                compiler_kind="deterministic",
                compiler=_DeclaredCandidateCompiler(candidate),
                idempotency_key=f"candidate:{_sha256(request['idempotency_key'])}",
            )
            result.update(
                {
                    key: compiled[key]
                    for key in (
                        "candidate_id",
                        "candidate_hash",
                        "evidence_hash",
                        "derivation_hash",
                    )
                }
            )
        receipt = _record_result(
            context,
            operation="platform_publish",
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=2 if candidate is not None else 1,
        )
        return _with_receipt(result, receipt)


def _refuse_human_authority(authority_key: str) -> None:
    """Write gate: the gateway never activates knowledge under a human authority.

    The gateway takes ``acceptance.approval_receipt_ref`` from the caller, so any
    string it names would pass as a person's approval. Only the organization admin
    decision routes mint that receipt from the authenticated user, so a human
    authority publishes there and nowhere else. Runs before any tenant read.
    """

    authority = knowledge_registry.authorities.get(authority_key)
    if authority is not None and authority.authority_type == "human":
        raise ValueError(
            "human-authority knowledge is published only by the organization admin "
            "decision route, not through the platform gateway"
        )


def _refuse_human_revision(revision: AcceptedKnowledgeRevision) -> None:
    """Write gate: knowledge a person approved changes only through the admin route."""

    if revision.authority_type == "human":
        raise ValueError(
            "knowledge approved by a person changes only through the organization admin "
            "decision route, not through the platform gateway"
        )


def _accepted_publication(
    platform_context: Any,
    request: Mapping[str, Any],
) -> Mapping[str, Any]:
    _refuse_human_authority(
        str((request.get("enduring_authority") or {}).get("authority_key") or "")
    )
    context = _knowledge_context(platform_context, write=True)
    knowledge_alias = current_tenant_db_alias()
    # THIS ENTRY POINT BINDS ITSELF, AS THE FIRST STATEMENT IN ITS OWN ATOMIC.
    # The reads below (KnowledgeCandidate, AcceptedKnowledgeRevision and
    # AcceptedKnowledgeRelationship, plus _relationship_endpoint_projection's
    # AcceptedKnowledgeProjection) are organization-scoped, and the routed
    # request atomic does not cover every consumer of this handler.  Unbound,
    # each matches zero rows under a role without BYPASSRLS and raises
    # nothing: an accepted publication would report 'candidate not found' on
    # a candidate that is present.
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        items = list(request["accepted_items"])
        if len(items) != 1:
            raise ValueError("accepted-publication v1 runtime requires one atomic item")
        item = items[0]
        if item["payload_hash"] != _sha256(item["payload"]):
            raise ValueError("accepted item payload hash mismatch")
        candidate = KnowledgeCandidate.objects.filter(
            organization_id=platform_context.organization.id,
            candidate_hash=request["candidate_hash"],
        ).first()
        if candidate is None:
            raise ValueError("accepted publication candidate not found")
        if (
            item["claim_type"] != candidate.claim_type
            or item["payload_hash"] != candidate.payload_hash
            or item["payload"] != candidate.payload
            or request["subject"]["canonical_id"] != candidate.subject_ref
        ):
            raise ValueError("accepted item does not match its persisted candidate")
        acceptance = request["acceptance"]
        if acceptance["candidate_hash"] != candidate.candidate_hash:
            raise ValueError("acceptance candidate hash mismatch")
        if acceptance["evidence_hash"] != candidate.evidence_hash:
            raise ValueError("acceptance evidence hash mismatch")
        action = request["action"]
        if action == "retract":
            revision = AcceptedKnowledgeRevision.objects.select_related(
                "projection"
            ).filter(
                organization_id=platform_context.organization.id,
                id=request["retracts_revision_id"],
            ).first()
            if revision is None:
                raise ValueError("accepted revision to retract was not found")
            _refuse_human_revision(revision)
            result = retract_accepted(
                context,
                projection_id=revision.projection_id,
                reason=str(item["payload"].get("reason") or "authority retraction"),
                authority_key=revision.authority_key,
                authority_receipt_ref=acceptance["decision_receipt_ref"],
                idempotency_key=request["idempotency_key"],
                expected_current_revision_id=revision.id,
            )
            return {
                "status": "retracted",
                "projection_only": True,
                "publication_revision_id": result["accepted_revision_id"],
                "receipt": result["receipt"],
            }
        publisher_key = _publisher_key(
            request["publisher"]["surface"], item["claim_type"]
        )
        previous = None
        if action == "supersede":
            previous = AcceptedKnowledgeRevision.objects.filter(
                organization_id=platform_context.organization.id,
                id=request["supersedes_revision_id"],
            ).first()
            if previous is None:
                raise ValueError("accepted revision to supersede was not found")
            _refuse_human_revision(previous)
        temporal = item.get("temporal_validity") or {}
        result = publish_accepted(
            context,
            registry=knowledge_registry,
            configuration=_registry_configuration(platform_context),
            candidate_id=candidate.id,
            publisher_key=publisher_key,
            authority_key=request["enduring_authority"]["authority_key"],
            object_type=request["subject"]["object_type"],
            idempotency_key=request["idempotency_key"],
            approval_receipt_ref=acceptance.get("approval_receipt_ref", ""),
            effective_at=_datetime(request["effective_at"]),
            as_of=_datetime(request["as_of"]),
            valid_until=_datetime(
                temporal.get("valid_until") or temporal.get("expires_at")
            ),
            contradiction_refs=item.get("contradicts_revision_ids", ()),
            access_policy_ref=str(
                platform_context.context_binding.get(
                    "knowledge_access_policy_ref", ""
                )
            ),
            expected_current_revision_id=(previous.id if previous is not None else None),
        )
        if item["item_type"] == "relationship":
            source = _relationship_endpoint_projection(
                platform_context.organization.id,
                item["relationship_from"],
            )
            target = _relationship_endpoint_projection(
                platform_context.organization.id,
                item["relationship_to"],
            )
            if source.id == target.id:
                raise ValueError("accepted relationship cannot reference itself")
            AcceptedKnowledgeRelationship.objects.get_or_create(
                organization_id=platform_context.organization.id,
                source_projection=source,
                target_projection=target,
                relationship_type=_relationship_type(item),
                defaults={"evidence_revision_id": result["accepted_revision_id"]},
            )
        return {
            "status": (
                "superseded"
                if action == "supersede" or result.get("supersedes_revision_id")
                else "published"
            ),
            "projection_only": True,
            "knowledge_object_id": result["projection_id"],
            "publication_revision_id": result["accepted_revision_id"],
            "receipt": result["receipt"],
        }


def _relationship_type(item: Mapping[str, Any]) -> str:
    """The edge's typed label: the claim's declared label, else the claim type.

    A domain link family (``research_fact_links.v1``) declares the label in the
    relationship claim's payload (``payload.relationship_type``) — the wire
    item schema is closed and authored outside this surface, so the label
    travels as the claim content it is. Without a declared label the item
    keeps the historical contract and the edge is typed by its claim type. A
    label is a stable snake_case key (the registry-key discipline); vocabulary
    ownership stays with the declaring contract family, so this boundary
    checks shape only.
    """

    validate_relationship_item(item)
    payload = item.get("payload") if isinstance(item.get("payload"), Mapping) else {}
    raw = str(
        payload.get("relationship_type") or item.get("claim_type") or ""
    ).strip().lower()
    if not raw or not re.fullmatch(r"[a-z][a-z0-9_]*", raw) or len(raw) > 120:
        raise ValueError("relationship_type must be a stable snake_case key")
    return raw


def _relationship_endpoint_projection(
    organization_id: Any,
    endpoint: Mapping[str, Any],
) -> AcceptedKnowledgeProjection:
    authority_key = str(endpoint["authority_ref"]["authority_key"])
    candidates = AcceptedKnowledgeProjection.all_objects.filter(
        organization_id=organization_id,
        object_type=endpoint["object_type"],
        subject_ref=endpoint["canonical_id"],
        status=AcceptedKnowledgeProjection.Status.ACTIVE,
    )
    matches = [
        row
        for row in candidates
        if AcceptedKnowledgeRevision.all_objects.filter(
            organization_id=organization_id,
            id=row.current_revision_id,
            authority_key=authority_key,
        ).exists()
    ]
    if len(matches) != 1:
        raise ValueError("relationship endpoint does not resolve to one accepted claim")
    return matches[0]


def _identity_resolution(
    platform_context: Any,
    request: Mapping[str, Any],
) -> Mapping[str, Any]:
    context = _knowledge_context(platform_context, write=True)
    if request["operation"] == "resolve":
        return resolve_identity_projection(
            context,
            object_type=request["object_type"],
            resolver=request["resolver"],
            identity_hints=request["identity_hints"],
            max_candidates=request["max_candidates"],
            idempotency_key=request["idempotency_key"],
        )
    return revise_identity_projection(
        context,
        object_type=request["object_type"],
        resolver=request["resolver"],
        decision=request["decision"],
        idempotency_key=request["idempotency_key"],
    )


def _outcome_observation(
    platform_context: Any,
    request: Mapping[str, Any],
) -> Mapping[str, Any]:
    if request["payload_hash"] != _sha256(request["payload"]):
        raise ValueError("outcome payload hash mismatch")
    authority = request["outcome_authority"]
    surface = str(authority["surface"]).strip().lower()
    direct = knowledge_registry.observers.get(surface)
    matches = [
        row.key
        for row in knowledge_registry.observers.values()
        if row.owner_surface == surface
    ]
    if direct is not None:
        observer_key = direct.key
    elif len(matches) == 1:
        observer_key = matches[0]
    else:
        raise ValueError("outcome authority does not resolve to one observer")
    result = observe_outcome(
        _knowledge_context(platform_context, write=True),
        registry=knowledge_registry,
        configuration=_registry_configuration(platform_context),
        observer_key=observer_key,
        authoritative_outcome_ref=authority["object_ref"],
        idempotency_key=request["idempotency_key"],
        occurred_at=_datetime(request["occurred_at"]),
        observed_at=_datetime(request["observed_at"]),
        payload=request["payload"],
        subject=request["subject"],
        observation_kind=request["observation_kind"],
        execution=request["execution"],
        correlation_id=request["correlation_id"],
        causation_id=request["causation_id"],
        action_receipt_ref=request["action_receipt_ref"],
        context_receipt_ref=request["context_receipt_ref"],
        evidence_refs=request.get("evidence_refs", ()),
    )
    return {
        "status": "recorded",
        "resolvable": False,
        "intake_evidence_id": result["observation_id"],
        "receipt": result["receipt"],
    }


def _delete(platform_context: Any, request: Mapping[str, Any]) -> Mapping[str, Any]:
    result = delete_knowledge(
        _knowledge_context(platform_context, write=True),
        provider_key=request["provider_key"],
        source_ref=request["source_ref"],
        reason=request["reason"],
        idempotency_key=request["idempotency_key"],
    )
    return {
        key: result[key]
        for key in ("tombstone_id", "invalidated_revision_ids", "receipt")
    }


def _reflection_read(platform_context, request):
    from .reflection import read_reflection_window
    return read_reflection_window(_knowledge_context(platform_context), as_of=_datetime(request["as_of"]))


def _reflection_lookup(platform_context, request):
    from .reflection_dependencies import candidate_inputs_available
    from .services import KnowledgeNotFound
    context = _knowledge_context(platform_context)
    candidate = KnowledgeCandidate.all_objects.filter(
        organization_id=context.organization_id, compiler_key="organization_knowledge_reflection",
        idempotency_key=request["idempotency_key"],
    ).first()
    if candidate is not None and not candidate_inputs_available(context, candidate):
        raise KnowledgeNotFound("reflection inputs are no longer available")
    result = {"candidate_id": str(candidate.id) if candidate else None, "activates_knowledge": False}
    # Lookup must stay fresh across an interrupted delivery; never replay absence.
    row = _record_result(replace(context, request_id=f"{context.request_id}:{uuid.uuid4()}"),
                         operation="reflection_lookup", request_hash=_sha256(request),
                         result=result, started=time.monotonic(), object_count=int(candidate is not None))
    return _with_receipt(result, row)


def _reflection_propose(platform_context, request):
    from .reflection import propose_reflection
    from .models import KnowledgeAccessReceipt
    from .services import KnowledgeNotFound
    from .services import KnowledgeAuthorizationError
    if WRITE_PERMISSION not in platform_context.permission_scope:
        raise KnowledgeAuthorizationError("reflection proposal requires write permission")
    context = _knowledge_context(platform_context, write=True)
    receipt = KnowledgeAccessReceipt.all_objects.filter(
        organization_id=context.organization_id, id=request["window_receipt_id"],
        operation="reflection_window", actor_id=context.actor_id,
    ).first()
    if receipt is None:
        raise KnowledgeNotFound("reflection window not found")
    window = _with_receipt(receipt.result_payload, receipt)
    return propose_reflection(context, window=window, finding=request["finding"],
                              derivation_manifest=request["derivation_manifest"],
                              idempotency_key=request["idempotency_key"])


def register_platform_service_handlers() -> None:
    """Register exact-version handlers without adding a second service catalog."""

    from command_center.platform_service_gateway import (
        register_platform_service_handler,
    )

    rows = (
        ("organization_knowledge.knowledge.reflection", "read_window", _reflection_read),
        ("organization_knowledge.knowledge.reflection", "lookup", _reflection_lookup),
        ("organization_knowledge.knowledge.reflection", "propose", _reflection_propose),
        ("organization_knowledge.knowledge.publish", "publish", _publish),
        ("organization_knowledge.knowledge.publish", "supersede", _publish),
        ("organization_knowledge.knowledge.resolve", "resolve", _resolve),
        ("organization_knowledge.knowledge.resolve", "search", _resolve),
        ("organization_knowledge.knowledge.expand", "expand", _expand),
        (
            "organization_knowledge.knowledge.operational-context",
            "prepare_context",
            _prepare_context,
        ),
        (
            "organization_knowledge.knowledge.evidence",
            "read_evidence",
            _evidence,
        ),
        ("organization_knowledge.knowledge.receipt", "read_receipt", _receipt),
        (
            "organization_knowledge.knowledge.identity-resolution",
            "resolve_identity",
            _identity_resolution,
        ),
        (
            "organization_knowledge.knowledge.identity-resolution",
            "merge_identity",
            _identity_resolution,
        ),
        (
            "organization_knowledge.knowledge.identity-resolution",
            "split_identity",
            _identity_resolution,
        ),
        (
            "organization_knowledge.knowledge.accepted-publication",
            "publish_accepted",
            _accepted_publication,
        ),
        (
            "organization_knowledge.knowledge.accepted-publication",
            "supersede_accepted",
            _accepted_publication,
        ),
        (
            "organization_knowledge.knowledge.accepted-publication",
            "retract_accepted",
            _accepted_publication,
        ),
        (
            "organization_knowledge.knowledge.outcome-observation",
            "observe_outcome",
            _outcome_observation,
        ),
        ("organization_knowledge.knowledge.delete", "delete", _delete),
        ("organization_knowledge.knowledge.delete", "tombstone", _delete),
    )
    for identity, operation, handler in rows:
        register_platform_service_handler(identity, "v1", operation, handler)


__all__ = [
    "register_platform_service_handlers",
]
