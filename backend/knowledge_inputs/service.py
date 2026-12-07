"""Governed, organization-bound submit and read operations for client surfaces.

THE CONTRACT IN ONE PARAGRAPH. A client surface is bound to one organization by a
declaration an administrator of that organization made (``declare_input_binding``
/ ``declare_output_binding``). Every submission is checked against that binding
before anything leaves this process, and every read is checked twice: the request
must be inside the binding, AND the rows the store returns must still be inside
it. A submission outside the binding is refused; a read whose answer reaches
outside it is refused too, rather than narrowed in silence, because an answer this
boundary did not ask for means the reader ignored the allow-lists.

AUTHORITY. Trusted context is minted here and nowhere else. :class:`InputRequestContext`
cannot be built from request JSON: it carries a private marker, it refuses an
ambient organization that disagrees with it, and it names the permission each
operation requires. The organization a request acts for comes from the
authenticated session (``request.organization``), never from a payload field; a
payload that names another organization is refused by name.

WHAT THIS LAYER DOES NOT DO. It stores no knowledge, activates no claim and
accepts nothing. Intake is non-activating by design (Organization Knowledge
publishes intake identities only), and acceptance stays with the registered
acceptance authority. It does not implement the store either: delivery and reads
go through the ports in :mod:`knowledge_inputs.ports` and fail closed when the
Organization Knowledge owner has not wired them.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence

from django.conf import settings
from django.db import connections, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from organization_knowledge.registries import (
    OrganizationKnowledgeRegistry,
    knowledge_registry,
)
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import get_current_organization_id
from tenancy.rls import bind_organization_session
from users.access_roles import (
    TENANT_ADMIN_ROLES,
    normalize_platform_role,
    resolve_actor_platform_role,
)

from . import ports
from .bindings import (
    OUTPUT_KINDS,
    BindingDeclarationError,
    InputBindingDeclaration,
    OutputBindingDeclaration,
    input_declaration_from_payload,
    normalize_key,
    output_declaration_from_payload,
)
from .models import (
    KnowledgeBindingStatus,
    KnowledgeInputBinding,
    KnowledgeInputEvent,
    KnowledgeOutputBinding,
)

#: Permissions this boundary checks. The two knowledge permissions are the ones
#: Organization Knowledge itself uses, so a submitter needs the same authority to
#: write knowledge it would need on the canonical route.
READ_PERMISSION = "organization_knowledge:read"
WRITE_PERMISSION = "organization_knowledge:write"
#: Declaring or revoking a binding is a governance act, minted only for a current
#: organization administrator.
DECLARE_PERMISSION = "knowledge_inputs:declare"

#: The actions a context can authorize.
_ACTION_PERMISSIONS: Mapping[str, tuple[str, ...]] = {
    "submit": (WRITE_PERMISSION,),
    "read": (READ_PERMISSION,),
    "declare": (DECLARE_PERMISSION, WRITE_PERMISSION),
}

MAX_PAYLOAD_BYTES = 1_000_000
MAX_SOURCE_REF = 512
MAX_IDEMPOTENCY_KEY = 255


class KnowledgeInputsError(ValueError):
    """Base error for the governed boundary."""


class KnowledgeInputsAuthorizationError(PermissionError, KnowledgeInputsError):
    """Trusted context, scope, or permission is absent."""


class KnowledgeInputsScopeError(KnowledgeInputsAuthorizationError):
    """Ambient organization scope is missing or disagrees with the trusted context."""


class BindingNotDeclared(KnowledgeInputsError):
    """No binding of that kind and key exists for this organization."""


class BindingRevoked(KnowledgeInputsError):
    """The newest decision for that binding revoked it."""


class SubmissionRefused(KnowledgeInputsError):
    """The submission falls outside the organization's active input binding."""


class OutputRefused(KnowledgeInputsError):
    """The read request, or the store's answer, falls outside the output binding."""


class KnowledgeInputsConflict(KnowledgeInputsError):
    """An idempotency key was reused for a different submission."""


_TRUSTED_CONTEXT_MARKER = object()


@dataclass(frozen=True)
class InputRequestContext:
    """Trusted request metadata. Raw JSON cannot produce this object."""

    organization_id: uuid.UUID
    actor_id: str
    permission_scope: tuple[str, ...]
    purpose: str
    request_id: str
    _marker: object

    @classmethod
    def from_authenticated_member(
        cls,
        *,
        request: Any,
        action: str,
        purpose: str,
        request_id: str,
    ) -> "InputRequestContext":
        """Mint context for an authenticated organization member's HTTP request.

        ``action`` decides the permission the context carries, and ``declare``
        re-checks the administrator role here even though the view already names
        ``IsOrganizationAdmin``: a permission class is one enforcement point, and a
        future view that names a weaker one must not turn declaration into a
        member-level act.
        """

        if action not in _ACTION_PERMISSIONS:
            raise KnowledgeInputsAuthorizationError(f"unknown action '{action}'")
        organization = getattr(request, "organization", None)
        user = getattr(request, "user", None)
        if organization is None or user is None or not getattr(user, "is_authenticated", False):
            raise KnowledgeInputsAuthorizationError(
                "an authenticated request bound to one organization is required"
            )
        role = resolve_actor_platform_role(actor=user, organization=organization)
        if role is None:
            raise KnowledgeInputsAuthorizationError(
                "the actor holds no role in this organization"
            )
        scope = list(_ACTION_PERMISSIONS[action])
        if action == "declare" and normalize_platform_role(role) not in TENANT_ADMIN_ROLES:
            raise KnowledgeInputsAuthorizationError(
                "declaring a knowledge binding requires an organization administrator"
            )
        return cls._build(
            organization=organization,
            actor_id=getattr(user, "pk", None) or getattr(user, "username", ""),
            permission_scope=scope,
            purpose=purpose,
            request_id=request_id,
        )

    @classmethod
    def from_system_principal(
        cls,
        *,
        organization: Any,
        actor_id: str,
        action: str,
        purpose: str,
        request_id: str,
    ) -> "InputRequestContext":
        """Mint context for an already-authorized in-process task."""

        if action not in _ACTION_PERMISSIONS:
            raise KnowledgeInputsAuthorizationError(f"unknown action '{action}'")
        if not str(actor_id or "").strip().startswith("system:"):
            raise KnowledgeInputsAuthorizationError("system actor id must use the system: prefix")
        return cls._build(
            organization=organization,
            actor_id=actor_id,
            permission_scope=_ACTION_PERMISSIONS[action],
            purpose=purpose,
            request_id=request_id,
        )

    @classmethod
    def _build(
        cls,
        *,
        organization: Any,
        actor_id: Any,
        permission_scope: Sequence[str],
        purpose: str,
        request_id: str,
    ) -> "InputRequestContext":
        organization_id = getattr(organization, "id", organization)
        try:
            organization_id = uuid.UUID(str(organization_id))
        except (TypeError, ValueError) as exc:
            raise KnowledgeInputsAuthorizationError("organization scope must be a UUID") from exc
        actor = str(actor_id or "").strip()
        purpose_text = str(purpose or "").strip()
        request_text = str(request_id or "").strip()
        permissions = tuple(
            sorted({str(value).strip() for value in permission_scope if str(value).strip()})
        )
        if not actor or not purpose_text or not request_text or not permissions:
            raise KnowledgeInputsAuthorizationError(
                "actor, purpose, request_id, and permission_scope are required"
            )
        return cls(
            organization_id=organization_id,
            actor_id=actor,
            permission_scope=permissions,
            purpose=purpose_text,
            request_id=request_text,
            _marker=_TRUSTED_CONTEXT_MARKER,
        )


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _validate_context(context: InputRequestContext, *, action: str) -> None:
    if (
        not isinstance(context, InputRequestContext)
        or context._marker is not _TRUSTED_CONTEXT_MARKER
    ):
        raise KnowledgeInputsAuthorizationError("typed trusted knowledge-input context is required")
    ambient = get_current_organization_id()
    if not ambient or str(ambient) != str(context.organization_id):
        raise KnowledgeInputsScopeError("ambient organization scope is missing or mismatched")
    for permission in _ACTION_PERMISSIONS[action]:
        if permission not in context.permission_scope:
            raise KnowledgeInputsAuthorizationError(f"permission scope lacks {permission}")


def _bind_database_scope(context: InputRequestContext, *, using: str) -> None:
    """Bind the authorized organization to strict Postgres RLS for this transaction.

    Non-Postgres vendors have no policy to bind, and the process manager is the
    only scope instrument there, so the bind is skipped rather than faked.
    """

    if connections[using].vendor != "postgresql":
        return
    if not getattr(settings, "TENANT_RLS_ENABLED", False):
        raise KnowledgeInputsScopeError(
            "strict knowledge-input storage requires TENANT_RLS_ENABLED"
        )
    if not bind_organization_session(str(context.organization_id), using=using):
        raise KnowledgeInputsScopeError("database organization scope could not be bound")


def _require_text(value: Any, field: str, *, max_length: int) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise KnowledgeInputsError(f"{field} must contain a non-whitespace value")
    if len(normalized) > max_length:
        raise KnowledgeInputsError(f"{field} exceeds the {max_length}-character limit")
    return normalized


def _parse_observed_at(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = parse_datetime(str(value or ""))
        if parsed is None:
            raise KnowledgeInputsError("observed_at must be an ISO 8601 date-time")
    if timezone.is_naive(parsed):
        raise KnowledgeInputsError("observed_at must include a timezone")
    return parsed


def _payload_hash(payload: Mapping[str, Any]) -> str:
    if not isinstance(payload, Mapping):
        raise KnowledgeInputsError("payload must be an object")
    encoded = _canonical_json(dict(payload)).encode("utf-8")
    if len(encoded) > MAX_PAYLOAD_BYTES:
        raise KnowledgeInputsError("payload exceeds the knowledge-input size limit")
    return hashlib.sha256(encoded).hexdigest()


def _latest(model, organization_id: Any, binding_key: str):
    return (
        model.all_objects.filter(organization_id=organization_id, binding_key=binding_key)
        .order_by("-revision", "-created_at")
        .first()
    )


def _active_binding(model, context: InputRequestContext, binding_key: str):
    binding = _latest(model, context.organization_id, binding_key)
    if binding is None:
        raise BindingNotDeclared(
            f"no '{binding_key}' binding is declared for this organization"
        )
    if binding.status != KnowledgeBindingStatus.ACTIVE:
        raise BindingRevoked(f"the '{binding_key}' binding was revoked")
    return binding


def _latest_revocable(model, context: InputRequestContext, binding_key: str):
    """The newest decision, provided a revocation is still meaningful for it.

    Revoking twice is not a second act. The first revocation already made the
    binding unusable, so the retry answers with that decision instead of either
    appending a third row or refusing the client for being early.
    """

    binding = _latest(model, context.organization_id, binding_key)
    if binding is None:
        raise BindingNotDeclared(
            f"no '{binding_key}' binding is declared for this organization"
        )
    return binding


def _decision_identity(*parts: Any) -> str:
    return _sha256(list(parts))[:32]


def _append_decision(
    model,
    *,
    context: InputRequestContext,
    binding_key: str,
    surface_key: str,
    contract_version: str,
    status: str,
    reason: str,
    fields: Mapping[str, Any],
) -> Any:
    """Append one decision revision, or return the identical one already recorded.

    Re-declaring byte-identical content is not a new decision: it returns the row
    that decision already produced, so a client watcher that polls the declaration
    route cannot grow the history. Anything else appends ``revision + 1``.
    """

    previous = _latest(model, context.organization_id, binding_key)
    revision = 1 if previous is None else previous.revision + 1
    receipt = _decision_identity(
        str(context.organization_id),
        binding_key,
        surface_key,
        contract_version,
        status,
        dict(fields),
    )
    if previous is not None and previous.decision_receipt_ref == receipt:
        return previous
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        return model.all_objects.create(
            organization_id=context.organization_id,
            binding_key=binding_key,
            surface_key=surface_key,
            revision=revision,
            contract_version=contract_version,
            status=status,
            decided_by=context.actor_id,
            decision_receipt_ref=receipt,
            decision_reason=reason,
            **fields,
        )


# --- declaration ------------------------------------------------------------


def declare_input_binding(
    context: InputRequestContext,
    payload: Mapping[str, Any],
    *,
    reason: str = "",
    registry: OrganizationKnowledgeRegistry = knowledge_registry,
) -> dict[str, Any]:
    """Declare what one client surface may submit in this organization."""

    _validate_context(context, action="declare")
    declaration: InputBindingDeclaration = input_declaration_from_payload(
        payload, registry
    )
    row = _append_decision(
        KnowledgeInputBinding,
        context=context,
        binding_key=declaration.key,
        surface_key=declaration.surface_key,
        contract_version=declaration.version,
        status=KnowledgeBindingStatus.ACTIVE,
        reason=reason,
        fields={
            "provider_keys": list(declaration.provider_keys),
            "object_types": list(declaration.object_types),
            "claim_types": list(declaration.claim_types),
        },
    )
    return _binding_payload(row)


def revoke_input_binding(
    context: InputRequestContext,
    *,
    binding_key: str,
    reason: str,
) -> dict[str, Any]:
    """Revoke the current input binding by appending the revoking decision."""

    _validate_context(context, action="declare")
    key = normalize_key(binding_key, "binding_key")
    binding = _latest_revocable(KnowledgeInputBinding, context, key)
    if binding.status == KnowledgeBindingStatus.REVOKED:
        return _binding_payload(binding)
    reason_text = _require_text(reason, "reason", max_length=512)
    row = _append_decision(
        KnowledgeInputBinding,
        context=context,
        binding_key=key,
        surface_key=binding.surface_key,
        contract_version=binding.contract_version,
        status=KnowledgeBindingStatus.REVOKED,
        reason=reason_text,
        fields={
            "provider_keys": list(binding.provider_keys),
            "object_types": list(binding.object_types),
            "claim_types": list(binding.claim_types),
        },
    )
    return _binding_payload(row)


def declare_output_binding(
    context: InputRequestContext,
    payload: Mapping[str, Any],
    *,
    reason: str = "",
    registry: OrganizationKnowledgeRegistry = knowledge_registry,
) -> dict[str, Any]:
    """Declare what one client surface may read back in this organization."""

    _validate_context(context, action="declare")
    declaration: OutputBindingDeclaration = output_declaration_from_payload(
        payload, registry
    )
    row = _append_decision(
        KnowledgeOutputBinding,
        context=context,
        binding_key=declaration.key,
        surface_key=declaration.surface_key,
        contract_version=declaration.version,
        status=KnowledgeBindingStatus.ACTIVE,
        reason=reason,
        fields={
            "output_kinds": list(declaration.output_kinds),
            "object_types": list(declaration.object_types),
            "claim_types": list(declaration.claim_types),
            "relationship_types": list(declaration.relationship_types),
            "grounding_provider_keys": list(declaration.grounding_provider_keys),
        },
    )
    return _binding_payload(row)


def revoke_output_binding(
    context: InputRequestContext,
    *,
    binding_key: str,
    reason: str,
) -> dict[str, Any]:
    """Revoke the current output binding by appending the revoking decision."""

    _validate_context(context, action="declare")
    key = normalize_key(binding_key, "binding_key")
    binding = _latest_revocable(KnowledgeOutputBinding, context, key)
    if binding.status == KnowledgeBindingStatus.REVOKED:
        return _binding_payload(binding)
    reason_text = _require_text(reason, "reason", max_length=512)
    row = _append_decision(
        KnowledgeOutputBinding,
        context=context,
        binding_key=key,
        surface_key=binding.surface_key,
        contract_version=binding.contract_version,
        status=KnowledgeBindingStatus.REVOKED,
        reason=reason_text,
        fields={
            "output_kinds": list(binding.output_kinds),
            "object_types": list(binding.object_types),
            "claim_types": list(binding.claim_types),
            "relationship_types": list(binding.relationship_types),
            "grounding_provider_keys": list(binding.grounding_provider_keys),
        },
    )
    return _binding_payload(row)


def current_bindings(context: InputRequestContext) -> dict[str, Any]:
    """The current input and output binding of every declared key in this organization."""

    _validate_context(context, action="read")
    return {
        "input_bindings": [
            _binding_payload(row) for row in _current_rows(KnowledgeInputBinding, context)
        ],
        "output_bindings": [
            _binding_payload(row) for row in _current_rows(KnowledgeOutputBinding, context)
        ],
    }


def _current_rows(model, context: InputRequestContext) -> list[Any]:
    """The newest decision per binding key. Older revisions stay as history."""

    newest: dict[str, Any] = {}
    rows = model.all_objects.filter(organization_id=context.organization_id).order_by(
        "binding_key", "-revision", "-created_at"
    )
    for row in rows:
        newest.setdefault(row.binding_key, row)
    return [newest[key] for key in sorted(newest)]


def _binding_payload(row: Any) -> dict[str, Any]:
    payload = {
        "binding_key": row.binding_key,
        "surface_key": row.surface_key,
        "version": row.contract_version,
        "revision": row.revision,
        "status": row.status,
        "decided_by": row.decided_by,
        "decision_receipt_ref": row.decision_receipt_ref,
        "created_at": row.created_at.isoformat(),
    }
    for field in (
        "provider_keys",
        "object_types",
        "claim_types",
        "output_kinds",
        "relationship_types",
        "grounding_provider_keys",
    ):
        if hasattr(row, field):
            payload[field] = list(getattr(row, field) or ())
    return payload


# --- submission -------------------------------------------------------------


def submit_input(
    context: InputRequestContext,
    *,
    binding_key: str,
    provider_key: str,
    object_type: str,
    source_ref: str,
    payload: Mapping[str, Any],
    observed_at: Any,
    idempotency_key: str,
    claim_type: str = "",
) -> dict[str, Any]:
    """Submit one piece of evidence through the organization's active input binding.

    The order is deliberate: trusted context, then the binding, then the envelope,
    then the ledger, then delivery. A refusal writes nothing. A retry of the same
    submission returns the recorded result without delivering twice; a retry with
    the same key and different content is a conflict, never a second write.
    """

    _validate_context(context, action="submit")
    key = normalize_key(binding_key, "binding_key")
    provider = normalize_key(provider_key, "provider_key")
    claim = normalize_key(claim_type, "claim_type") if str(claim_type or "").strip() else ""
    object_type_text = _require_text(object_type, "object_type", max_length=120)
    source = _require_text(source_ref, "source_ref", max_length=MAX_SOURCE_REF)
    idem = _require_text(idempotency_key, "idempotency_key", max_length=MAX_IDEMPOTENCY_KEY)
    observed = _parse_observed_at(observed_at)
    payload_hash = _payload_hash(payload)
    binding = _active_binding(KnowledgeInputBinding, context, key)
    if provider not in (binding.provider_keys or ()):
        raise SubmissionRefused(
            f"provider '{provider}' is outside binding '{key}', which allows: "
            + ", ".join(binding.provider_keys or ())
        )
    if object_type_text not in (binding.object_types or ()):
        raise SubmissionRefused(
            f"object type '{object_type_text}' is outside binding '{key}', which allows: "
            + ", ".join(binding.object_types or ())
        )
    if claim and claim not in (binding.claim_types or ()):
        raise SubmissionRefused(
            f"claim type '{claim}' is outside binding '{key}', which allows: "
            + ", ".join(binding.claim_types or ())
        )

    envelope = {
        "organization_id": str(context.organization_id),
        "binding": {"key": binding.binding_key, "version": binding.contract_version},
        "surface_key": binding.surface_key,
        "provider_key": provider,
        "object_type": object_type_text,
        "claim_type": claim,
        "source_ref": source,
        "payload": dict(payload),
        "payload_hash": payload_hash,
        "observed_at": observed.isoformat(),
        "idempotency_key": idem,
        "submitted_by": context.actor_id,
        "request_id": context.request_id,
    }
    # THE HASH IS THE SUBMISSION'S CONTENT, and ``observed_at`` is deliberately
    # not part of it. An idempotency key exists so a client can retry a request it
    # never saw answered; a retry re-reads the clock, and hashing that field would
    # turn every legitimate retry into a conflict about a timestamp the client
    # cannot reproduce. The recorded value is returned on the replay instead, so
    # the client still learns which ``observed_at`` was accepted.
    request_hash = _sha256(
        {
            "operation": "knowledge_input_submit",
            "binding": envelope["binding"],
            "provider_key": provider,
            "object_type": object_type_text,
            "claim_type": claim,
            "source_ref": source,
            "payload_hash": payload_hash,
        }
    )

    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        # Serialize only submissions sharing one organization and idempotency key.
        if connections[alias].vendor == "postgresql":
            with connections[alias].cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    [f"knowledge-input:{context.organization_id}:{idem}"],
                )
        replay = KnowledgeInputEvent.all_objects.filter(
            organization_id=context.organization_id,
            idempotency_key=idem,
        ).first()
        if replay is not None:
            if replay.canonical_refs.get("request_hash") != request_hash:
                raise KnowledgeInputsConflict(
                    "idempotency key was used for a different submission"
                )
            return _submission_payload(replay)

        result = ports.deliver_intake(envelope)
        revision_id = str(result.get("revision_id") or "").strip()
        if not revision_id:
            raise ports.KnowledgeInputsUnavailable(
                "the Organization Knowledge intake returned no revision identity"
            )
        canonical_refs = {
            "request_hash": request_hash,
            "revision_id": revision_id,
            "knowledge_object_id": str(result.get("knowledge_object_id") or ""),
            "candidate_id": str(result.get("candidate_id") or ""),
            "candidate_hash": str(result.get("candidate_hash") or ""),
            "evidence_hash": str(result.get("evidence_hash") or ""),
            **{key: str(result[key]) for key in ("publish_receipt_id", "candidate_receipt_id") if result.get(key)},
        }
        event = KnowledgeInputEvent.all_objects.create(
            organization_id=context.organization_id,
            binding=binding,
            provider_key=provider,
            object_type=object_type_text,
            claim_type=claim,
            source_ref=source,
            payload_hash=payload_hash,
            idempotency_key=idem,
            observed_at=observed,
            submitted_by=context.actor_id,
            request_id=context.request_id,
            canonical_refs=canonical_refs,
        )
    return _submission_payload(event)


def _submission_payload(event: KnowledgeInputEvent) -> dict[str, Any]:
    return {
        "submission_id": str(event.id),
        "binding": {
            "binding_key": event.binding.binding_key,
            "version": event.binding.contract_version,
            "revision": event.binding.revision,
        },
        "provider_key": event.provider_key,
        "object_type": event.object_type,
        "claim_type": event.claim_type,
        "source_ref": event.source_ref,
        "payload_hash": event.payload_hash,
        "idempotency_key": event.idempotency_key,
        "observed_at": event.observed_at.isoformat(),
        "canonical_refs": dict(event.canonical_refs or {}),
        # Stated on every response because it is the whole point of the boundary:
        # intake is recorded, it is not knowledge anyone can resolve yet.
        "activates_knowledge": False,
    }


# --- governed reads ---------------------------------------------------------


def read_outputs(
    context: InputRequestContext,
    *,
    binding_key: str,
    kind: str,
    query: str = "",
    object_types: Sequence[str] = (),
    claim_types: Sequence[str] = (),
    relationship_types: Sequence[str] = (),
    brief_ref: str = "",
    limit: int = 20,
) -> dict[str, Any]:
    """Read one governed output kind inside the organization's output binding."""

    _validate_context(context, action="read")
    if kind not in OUTPUT_KINDS:
        raise OutputRefused(f"'{kind}' is not a governed output kind")
    key = normalize_key(binding_key, "binding_key")
    binding = _active_binding(KnowledgeOutputBinding, context, key)
    if kind not in (binding.output_kinds or ()):
        raise OutputRefused(
            f"binding '{key}' does not grant '{kind}'; it grants: "
            + ", ".join(binding.output_kinds or ())
        )

    requested_types = [
        _require_text(value, "object_type", max_length=120) for value in object_types
    ]
    if outside := sorted(set(requested_types) - set(binding.object_types or ())):
        raise OutputRefused(
            "object types are outside the binding: " + ", ".join(outside)
        )
    requested_claims = [_require_text(value, "claim_type", max_length=120) for value in claim_types]
    if outside := sorted(set(requested_claims) - set(binding.claim_types or ())):
        raise OutputRefused("claim types are outside the binding: " + ", ".join(outside))
    requested_relationships = [
        _require_text(value, "relationship_type", max_length=120)
        for value in relationship_types
    ]
    if requested_relationships and kind != "typed_relationship":
        raise OutputRefused("relationship types apply only to a typed_relationship read")
    if outside := sorted(
        set(requested_relationships) - set(binding.relationship_types or ())
    ):
        raise OutputRefused(
            "relationship types are outside the binding: " + ", ".join(outside)
        )
    if kind == "typed_relationship" and not requested_relationships:
        # The declaration IS the grant: a typed_relationship binding names the
        # predicates the surface may read, so an unnarrowed read means "all of
        # them" rather than "refuse the caller for omitting a parameter".
        requested_relationships = list(binding.relationship_types or ())
    if limit < 1 or limit > 200:
        raise OutputRefused("limit must be between 1 and 200")

    request = {
        "organization_id": str(context.organization_id),
        "kind": kind,
        "binding": {
            "binding_key": binding.binding_key,
            "surface_key": binding.surface_key,
            "version": binding.contract_version,
            "revision": binding.revision,
        },
        "query": str(query or "").strip(),
        "object_types": requested_types or list(binding.object_types or ()),
        "claim_types": requested_claims or list(binding.claim_types or ()),
        "relationship_types": requested_relationships,
        "grounding_provider_keys": (
            list(binding.grounding_provider_keys or ()) if kind == "grounded_brief" else []
        ),
        "brief_ref": str(brief_ref or "").strip(),
        "limit": limit,
        "requested_by": context.actor_id,
        "request_id": context.request_id,
    }
    payload = ports.read_output(kind, request)
    rows = payload.get("rows")
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        raise OutputRefused("the output reader returned no rows collection")
    _verify_rows_inside_binding(binding, kind, rows)
    return {
        "kind": kind,
        "binding": request["binding"],
        "rows": list(rows),
        "row_count": len(rows),
        **{key: payload[key] for key in ("receipt", "scanned_count", "scan_complete") if key in payload},
        "as_of": timezone.now().isoformat(),
    }


def _verify_rows_inside_binding(binding: Any, kind: str, rows: Sequence[Any]) -> None:
    """The store's answer must stay inside the binding that produced the question.

    Checked rather than trusted: a reader that ignored the allow-lists would
    otherwise widen a tenant's exposure while this boundary reported success. Each
    row carries ``claim_type`` and ``object_type``; a grounded brief also carries
    the providers that ground it, and a typed relationship its predicate.
    """

    allowed_claims = set(binding.claim_types or ())
    allowed_objects = set(binding.object_types or ())
    allowed_relationships = set(binding.relationship_types or ())
    allowed_grounding = set(binding.grounding_provider_keys or ())
    for row in rows:
        if not isinstance(row, Mapping):
            raise OutputRefused("the output reader returned a row that is not an object")
        claim_type = str(row.get("claim_type") or "").strip()
        if claim_type and claim_type not in allowed_claims:
            raise OutputRefused(
                f"the output reader returned claim type '{claim_type}' outside the binding"
            )
        object_type = str(row.get("object_type") or "").strip()
        if object_type and object_type not in allowed_objects:
            raise OutputRefused(
                f"the output reader returned object type '{object_type}' outside the binding"
            )
        if kind == "typed_relationship":
            relationship = str(row.get("relationship_type") or "").strip()
            if relationship not in allowed_relationships:
                raise OutputRefused(
                    f"the output reader returned relationship '{relationship}' outside the binding"
                )
        if kind == "grounded_brief":
            grounding = row.get("grounding_provider_keys") or ()
            if outside := sorted(set(grounding) - allowed_grounding):
                raise OutputRefused(
                    "the output reader grounded a brief in providers outside the binding: "
                    + ", ".join(outside)
                )


__all__ = [
    "BindingDeclarationError",
    "BindingNotDeclared",
    "BindingRevoked",
    "DECLARE_PERMISSION",
    "InputRequestContext",
    "KnowledgeInputsAuthorizationError",
    "KnowledgeInputsConflict",
    "KnowledgeInputsError",
    "KnowledgeInputsScopeError",
    "OutputRefused",
    "READ_PERMISSION",
    "SubmissionRefused",
    "WRITE_PERMISSION",
    "current_bindings",
    "declare_input_binding",
    "declare_output_binding",
    "read_outputs",
    "revoke_input_binding",
    "revoke_output_binding",
    "submit_input",
]
