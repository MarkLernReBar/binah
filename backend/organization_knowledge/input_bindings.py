"""The Organization Knowledge half of the governed knowledge-input boundary.

WHAT THIS MODULE IS. :mod:`knowledge_inputs` owns the boundary: declared,
organization-bound permissions, the shared registry contracts, the request
shapes and the refusals. It deliberately stores nothing and says so at its
``ports.py``: the owning surface registers ``deliver``, one ``read`` per
governed output kind, and one ``observe`` per outcome observer contract, at its
own startup. This module is that registration, and each registration is a thin
adapter onto an operation this app already owns:

============================  ==============================================
port                          canonical operation here
============================  ==============================================
``deliver``                   ``services.publish`` then
                              ``derivation.compile_candidate``
``read accepted_fact``        ``lifecycle.browse_accepted_page``
``read grounded_brief``       ``Brief`` + ``PlaybookSourceBinding``, each
                              citation resolved by ``wiki._binding_citation``
``read typed_relationship``   ``lifecycle._visible_relationship_queryset``
``observe`` (both contracts)  ``lifecycle.observe_outcome``
============================  ==============================================

NOTHING HERE INVENTS A ROW. Every field a row carries was read from a stored
row or derived by the store's own helper for it. There is no fallback, no
"probably fine" provider, no empty-but-successful answer: a request the store
cannot serve raises :class:`KnowledgeInputBindingRefused` naming the reason, and
that refusal travels back through the boundary as a typed 400 with nothing
written.

TRUSTED CONTEXT IS MINTED HERE, FROM THE BOUNDARY'S OWN ENVELOPE. The boundary
has already proved the actor is an authenticated member of the organization and
that the request is inside the organization's active binding. The store re-proves
what it needs anyway, because a boundary is one enforcement point and the store
is the one it is guarding:

* the organization must exist and be active;
* the named actor must resolve to an account that still holds an ``ACTIVE``
  ``Membership`` row in **that** organization -- role resolution goes through
  ``users.access_roles.resolve_actor_platform_role``, the one authority for it;
* the actor's knowledge access grants are resolved through
  ``access_grants.effective_access_grants``, so a read sees exactly the accepted
  claims that member may see, not everything the organization holds;
* the native context is a system principal carrying the boundary's actor, because
  ``KnowledgeRequestContext`` only accepts a system- or capability-minted
  context and HTTP JSON cannot produce one.

TENANT SCOPING IS EXPLICIT. Every entry binds ``tenancy.context
.organization_scope`` around its work, so the ambient organization the store's
own ``_validate_context`` compares against is the one in the envelope -- on a
request leg that is a no-op (the middleware already bound it), on a worker or
management-command leg it is the difference between an honest refusal and a read
that matches zero rows.

WHAT THE INTAKE ADAPTER STORES. ``services.publish`` writes the source revision
and its evidence, and it activates nothing. When the submission declared a claim
type, ``derivation.compile_candidate`` then compiles the declared candidate --
which validates the payload against its registered interpretation family, so a
malformed research fact is refused at compile rather than stringified into an
accepted claim later. Acceptance stays where it belongs: a separate governed act
by the registered acceptance authority.

THE ONE THING THE INTAKE ENVELOPE CANNOT CARRY IS A SUBJECT. A claim needs a
subject to become a projection, and the boundary's envelope names the source
record (``source_ref``) but not the subject of the assertion. A submission that
declares a claim type therefore carries its subject in the payload
(``subject_ref``, or ``subject.canonical_id``); one that does not is refused by
name rather than given an identity the store guessed.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence

from django.db import transaction
from django.db.models import F, OuterRef, Q, Subquery
from django.utils.dateparse import parse_datetime

from knowledge_inputs.ports import StoreRefusal
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import organization_scope
from users.access_roles import resolve_actor_platform_role
from users.models import Organization, User

from .access_grants import effective_access_grants
from .derivation import compile_candidate
from .lifecycle import (
    # The store's own single authorities for the three jobs below. ``views.py``
    # imports the same two authorization helpers, so this is the package's
    # existing idiom rather than a second idea of who may see an edge or a claim.
    _accepted_revision_is_authorized,
    _record_result,
    _visible_relationship_queryset,
    _workspace_revision_text,
    browse_accepted_page,
    observe_outcome,
)
from .models import AcceptedKnowledgeRevision, Brief
from .playbook import MAX_SLOTS, Playbook, PlaybookSourceBinding
from .registries import OrganizationRegistryConfiguration, knowledge_registry
from .services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeRequestContext,
    _bind_database_scope,
    publish,
)
from .wiki import _binding_citation

#: The deterministic compiler key/version the intake adapter compiles with.
#: Stable strings: they are recorded on every candidate and receipt, so changing
#: them is a contract change, not a rename.
INTAKE_COMPILER_KEY = "knowledge_input_intake"
INTAKE_COMPILER_VERSION = "v1"

#: One page of ``browse_accepted_page`` is at most 100 claims; a governed read may
#: ask for 200. The scan is bounded so one read cannot walk an unbounded brain.
ACCEPTED_PAGE_SIZE = 100
MAX_ACCEPTED_SCAN_PAGES = 50

#: Briefs and their pinned playbook's slot bindings are bounded by the registry's
#: own slot ceiling (``playbook.MAX_SLOTS``), plus a scan ceiling for the briefs.
MAX_BRIEF_SCAN = 500

#: A typed-relationship read filters in the store, so it walks the matching set in
#: batches until the limit is met. The ceiling bounds one read on a large library.
RELATIONSHIP_BATCH_SIZE = 200
MAX_RELATIONSHIP_SCAN = 2000

#: ``KnowledgeAccessReceipt.request_id`` / ``purpose`` are CharField(255).
_MAX_RECEIPT_TEXT = 200
_SYSTEM_REASON = (
    "the knowledge-input boundary delivered this operation for an authorized member"
)
_KEY_SHAPE = re.compile(r"^[a-z0-9][a-z0-9_]{0,119}$")


class KnowledgeInputBindingError(StoreRefusal):
    """Base class for a knowledge-input request this store refuses."""


class KnowledgeInputBindingRefused(KnowledgeInputBindingError):
    """The request is malformed, unauthorized, or outside the store's contract."""


# --- small normalized readers ----------------------------------------------


def _text(value: Any, label: str, *, max_length: int) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise KnowledgeInputBindingRefused(f"{label} must contain a non-whitespace value")
    if len(normalized) > max_length:
        raise KnowledgeInputBindingRefused(
            f"{label} exceeds the {max_length}-character limit"
        )
    return normalized


def _key_list(values: Any, label: str) -> tuple[str, ...]:
    """The binding allow-list a read request carries, refused when absent.

    The boundary always sends the declared list (narrowed or whole), so an empty
    one here is a wiring mistake rather than a client's request. Refusing by name
    is what stops an empty allow-list from reading as "everything".
    """

    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise KnowledgeInputBindingRefused(f"{label} must be a list of registry keys")
    normalized = tuple(str(value or "").strip().lower() for value in values)
    if not normalized:
        raise KnowledgeInputBindingRefused(
            f"{label} must name at least one key: a governed read is defined by its binding"
        )
    for value in normalized:
        if not _KEY_SHAPE.fullmatch(value):
            raise KnowledgeInputBindingRefused(
                f"{label} contains '{value}', which is not a registry key shape"
            )
    return tuple(dict.fromkeys(normalized))


def _limit(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise KnowledgeInputBindingRefused("limit must be an integer between 1 and 200")
    if not 1 <= value <= 200:
        raise KnowledgeInputBindingRefused("limit must be between 1 and 200")
    return value


def _moment(value: Any, label: str) -> datetime:
    parsed = value if isinstance(value, datetime) else parse_datetime(str(value or ""))
    if parsed is None:
        raise KnowledgeInputBindingRefused(f"{label} must be an ISO 8601 date-time")
    if parsed.tzinfo is None:
        raise KnowledgeInputBindingRefused(f"{label} must include a timezone")
    return parsed


def _canonical_hash(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _store_idempotency_key(kind: str, binding_key: str, idempotency_key: str) -> str:
    """The store's own idempotency key, namespaced by kind and binding.

    ``KnowledgeRevision`` and ``KnowledgeCandidate`` hold ``(organization,
    idempotency_key)`` unique ACROSS surfaces, so a client key reused by another
    surface would otherwise collide with (or silently replay) this one. The
    boundary's own ledger keeps the client's key verbatim; this is the store's
    private form of it, deterministic so a retry replays and readable so an
    operator can trace it.
    """

    composed = f"knowledge-inputs:{kind}:{binding_key}:{idempotency_key}"
    if len(composed) <= 255:
        return composed
    digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:40]
    return f"knowledge-inputs:{kind}:{binding_key}:{digest}"


# --- trusted context -------------------------------------------------------


def _organization(organization_id: Any) -> Organization:
    try:
        org_uuid = uuid.UUID(str(organization_id))
    except (TypeError, ValueError) as exc:
        raise KnowledgeInputBindingRefused("organization_id must be a UUID") from exc
    organization = Organization.objects.filter(id=org_uuid, is_active=True).first()
    if organization is None:
        raise KnowledgeInputBindingRefused(
            "the organization is unknown or inactive; no knowledge operation was performed"
        )
    return organization


def _account(actor_ref: str) -> User | None:
    """The account the boundary named: a primary key when it is one, else a username.

    The boundary sends ``user.pk`` and falls back to ``user.username``, so a
    username that happens to be all digits must still resolve: the primary-key
    lookup is tried first and the username lookup answers when no row matches it.
    """

    if actor_ref.isdigit():
        account = User.objects.filter(pk=int(actor_ref)).first()
        if account is not None:
            return account
    return User.objects.filter(username=actor_ref).first()


@dataclass(frozen=True)
class _BoundActor:
    """One authorized actor, resolved once and re-minted per native operation.

    Every native service records its own ``KnowledgeAccessReceipt`` keyed by
    ``(organization, request_id)`` and refuses to reuse one request id for a
    different operation. A governed read that pages, and an intake that publishes
    *and* compiles, are therefore several operations: each takes a context with a
    distinct ``request_id`` suffix, minted from this one resolved actor so the
    membership and grant reads happen once.
    """

    organization: Organization
    actor_id: str
    access_grants: tuple[str, ...]
    purpose: str
    request_id: str

    def context(self, step: str, *, write: bool) -> KnowledgeRequestContext:
        return KnowledgeRequestContext.from_system_principal(
            organization=self.organization,
            actor_id=self.actor_id,
            # Least privilege: a write context carries the write permission only,
            # a read context the read permission only. Neither is a licence to do
            # the other thing on the way to its own operation.
            permission_scope=(WRITE_PERMISSION,) if write else (READ_PERMISSION,),
            purpose=self.purpose,
            request_id=f"{self.request_id}:{step}",
            access_grants=self.access_grants,
            system_actor_reason=_SYSTEM_REASON,
        )


def _bound_actor(
    organization: Organization,
    *,
    actor_ref: Any,
    purpose: str,
    request_id: Any = "",
) -> _BoundActor:
    """Resolve the boundary's actor to a member of this organization.

    A ``system:`` actor carries its own authorization and its grants are
    explicitly empty -- never "everything". A human actor must still hold an
    active membership here, and their knowledge grants are resolved through the
    canonical membership-bound resolver.
    """

    text = _text(actor_ref, "the requesting actor", max_length=255)
    native_actor = text
    grants: tuple[str, ...] = ()
    if not text.startswith("system:"):
        account = _account(text)
        if account is None:
            raise KnowledgeInputBindingRefused(
                f"actor '{text}' is not an account on this server"
            )
        if resolve_actor_platform_role(actor=account, organization=organization) is None:
            raise KnowledgeInputBindingRefused(
                "the actor holds no membership role in this organization"
            )
        grants = tuple(effective_access_grants(organization=organization, actor=account))
        native_actor = f"system:knowledge_inputs:user:{account.pk}"
    supplied = str(request_id or "").strip()[:_MAX_RECEIPT_TEXT]
    base = (
        f"knowledge-inputs:{supplied}" if supplied else f"knowledge-inputs:{uuid.uuid4().hex[:12]}"
    )
    return _BoundActor(
        organization=organization,
        actor_id=native_actor,
        access_grants=grants,
        purpose=_text(purpose, "purpose", max_length=255),
        request_id=base,
    )


def _registry_configuration(organization_id: Any) -> OrganizationRegistryConfiguration:
    """Pin exactly the registry versions this process has registered.

    The same rule the platform gateway applies (``platform_service_handlers
    ._registry_configuration``): an organization's route is enabled only for a
    contract key AND its version, so a pin set must cover every enabled key.
    """

    collections = (
        knowledge_registry.providers,
        knowledge_registry.publishers,
        knowledge_registry.authorities,
        knowledge_registry.observers,
    )
    keys = sorted({key for collection in collections for key in collection})
    versions = {
        key: contract.version for collection in collections for key, contract in collection.items()
    }
    return OrganizationRegistryConfiguration(
        organization_id=str(organization_id),
        provider_keys=tuple(sorted(knowledge_registry.providers)),
        publisher_keys=tuple(sorted(knowledge_registry.publishers)),
        authority_keys=tuple(sorted(knowledge_registry.authorities)),
        observer_keys=tuple(sorted(knowledge_registry.observers)),
        version_pins=tuple((key, versions[key]) for key in keys),
    )


# --- intake ----------------------------------------------------------------


def _subject_ref(payload: Mapping[str, Any]) -> str:
    """The subject of the assertion, from the payload the client submitted."""

    direct = str(payload.get("subject_ref") or "").strip()
    if direct:
        return direct
    subject = payload.get("subject")
    if isinstance(subject, Mapping):
        nested = str(subject.get("canonical_id") or "").strip()
        if nested:
            return nested
    raise KnowledgeInputBindingRefused(
        "a submission that declares a claim type must name the claim's subject: "
        "payload.subject_ref, or payload.subject.canonical_id"
    )


@dataclass(frozen=True)
class _IntakeCompiler:
    """Compile the submitted evidence into the closed candidate shape.

    The candidate is the submitted payload verbatim: the accepted fact must carry
    exactly the bytes the provider observed, and the store validates that payload
    against its registered interpretation family (``fact_interpretation
    .validate_claim_payload``) at compile time. The epistemic class is
    ``observed`` -- the provider observed the record the claim is drawn from; it
    is not a person's assertion and it is not derived.
    """

    claim_type: str

    def __call__(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        payload = request["payload"]
        source_revision_id = str(request["source_revision_id"])
        anchor_refs = payload.get("anchor_refs")
        return {
            "claim_type": self.claim_type,
            "subject_ref": _subject_ref(payload),
            "anchor_refs": list(anchor_refs) if isinstance(anchor_refs, list) else [],
            "payload": dict(payload),
            "epistemic_class": "observed",
            "compiler_receipt_ref": f"{INTAKE_COMPILER_KEY}:{source_revision_id}",
            "derivation": {
                "compiler": INTAKE_COMPILER_KEY,
                "source_revision_id": source_revision_id,
                "object_type": str(request.get("object_type") or ""),
                "source_ref": str(request.get("source_ref") or ""),
                "claim_type": self.claim_type,
            },
        }


def deliver_intake(envelope: Mapping[str, Any]) -> Mapping[str, Any]:
    """Persist one validated intake envelope and, when declared, its candidate.

    Returns the canonical identities the boundary records: ``revision_id`` (the
    one field it requires), ``knowledge_object_id``, and -- when the submission
    declared a claim type -- ``candidate_id``, ``candidate_hash`` and
    ``evidence_hash``. The publish and compile receipt ids come back too, so a
    caller working inside this process can point at the row that recorded the
    write.
    """

    organization = _organization(envelope.get("organization_id"))
    binding = envelope.get("binding") or {}
    if not isinstance(binding, Mapping):
        raise KnowledgeInputBindingRefused("binding must be an object")
    binding_key = _text(binding.get("key"), "binding.key", max_length=120)
    provider_key = str(envelope.get("provider_key") or "").strip().lower()
    object_type = _text(envelope.get("object_type"), "object_type", max_length=120)
    claim_type = str(envelope.get("claim_type") or "").strip().lower()
    source_ref = _text(envelope.get("source_ref"), "source_ref", max_length=512)
    payload = envelope.get("payload")
    if not isinstance(payload, Mapping):
        raise KnowledgeInputBindingRefused("payload must be an object")
    observed_at = _moment(envelope.get("observed_at"), "observed_at")
    idempotency_key = _text(
        envelope.get("idempotency_key"), "idempotency_key", max_length=255
    )
    submitted_by = _text(envelope.get("submitted_by"), "submitted_by", max_length=255)

    supplied_hash = str(envelope.get("payload_hash") or "").strip()
    if supplied_hash and supplied_hash != _canonical_hash(dict(payload)):
        raise KnowledgeInputBindingRefused(
            "payload_hash does not match the payload that was submitted"
        )

    # A provider the registry does not know would be recorded as the source of
    # evidence nobody governs; a provider that does not publish this object type
    # would be recorded as the source of a record it cannot produce.
    provider = knowledge_registry.providers.get(provider_key)
    if provider is None:
        raise KnowledgeInputBindingRefused(
            f"evidence provider '{provider_key}' is not registered"
        )
    if object_type not in provider.object_types:
        raise KnowledgeInputBindingRefused(
            f"evidence provider '{provider_key}' does not publish object type "
            f"'{object_type}'; it publishes: " + ", ".join(provider.object_types)
        )
    if claim_type and claim_type not in knowledge_registry.claim_types:
        raise KnowledgeInputBindingRefused(f"claim type '{claim_type}' is not registered")

    with organization_scope(organization=organization):
        actor = _bound_actor(
            organization,
            actor_ref=submitted_by,
            purpose=f"knowledge_inputs:intake:{binding_key}",
            request_id=envelope.get("request_id"),
        )
        published = publish(
            actor.context("publish", write=True),
            provider_key=provider_key,
            object_type=object_type,
            source_ref=source_ref,
            payload=dict(payload),
            observed_at=observed_at,
            idempotency_key=_store_idempotency_key("intake", binding_key, idempotency_key),
            receipt_metadata={
                "consumer_surface": "knowledge_inputs",
                "binding_key": binding_key,
                "binding_version": str(binding.get("version") or ""),
                "surface_key": str(envelope.get("surface_key") or ""),
                "claim_type": claim_type,
                "submitted_by": submitted_by,
                "knowledge_inputs_request_id": str(envelope.get("request_id") or "")[:255],
            },
        )
        result: dict[str, Any] = {
            "revision_id": published["revision_id"],
            "knowledge_object_id": published["knowledge_object_id"],
            "publish_receipt_id": published["receipt"]["receipt_id"],
            "candidate_id": "",
            "candidate_hash": "",
            "evidence_hash": "",
            "candidate_receipt_id": "",
        }
        if claim_type:
            candidate = compile_candidate(
                actor.context("candidate", write=True),
                source_revision_id=published["revision_id"],
                compiler_key=INTAKE_COMPILER_KEY,
                compiler_version=INTAKE_COMPILER_VERSION,
                compiler_kind="deterministic",
                compiler=_IntakeCompiler(claim_type=claim_type),
                idempotency_key=_store_idempotency_key(
                    "candidate", binding_key, idempotency_key
                ),
            )
            result.update(
                candidate_id=candidate["candidate_id"],
                candidate_hash=candidate["candidate_hash"],
                evidence_hash=candidate["evidence_hash"],
                candidate_receipt_id=candidate["receipt"]["receipt_id"],
            )
    return result


# --- governed reads --------------------------------------------------------


def _bound_read_result(
    context: KnowledgeRequestContext,
    request: Mapping[str, Any],
    rows: list[dict[str, Any]],
    scanned: int,
    complete: bool,
    started: float,
) -> dict[str, Any]:
    """Receipt for the exact rows returned under this version of the binding."""
    alias = current_tenant_db_alias()
    result = {"rows": rows, "scanned_count": scanned, "scan_complete": complete}
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        receipt = _record_result(
            context, bind_access_grants=True, operation=f"knowledge_input_{request['kind']}",
            request_hash=_canonical_hash(dict(request)), result=result, started=started,
            object_count=len(rows),
            metadata={"consumer_surface": "knowledge_inputs", "binding": request["binding"]},
        )
    return {**result, "receipt": {"receipt_id": str(receipt.id), "request_id": receipt.request_id}}


def read_accepted_fact(request: Mapping[str, Any]) -> Mapping[str, Any]:
    """Accepted current claims, inside the binding's object and claim allow-lists.

    ``lifecycle.browse_accepted_page`` is the operator read: it applies the
    member's access grants to every projection, applies the reflection dependency
    rule, records a read receipt and pages a signed cursor. It does not filter by
    object or claim type, so this adapter filters the answer to the binding's
    allow-lists -- which is the grant the boundary asked the question with -- and
    stops at the requested limit.

    Each row is the store's own claim payload: claim and projection identity,
    claim type, object type, subject, text, authority, epistemic class, revision
    number, anchor refs, context dimensions, the payload, the derivation, the
    evidence rows it rests on and its contradiction refs. Nothing is added.
    """

    organization = _organization(request.get("organization_id"))
    object_types = _key_list(request.get("object_types"), "object_types")
    claim_types = _key_list(request.get("claim_types"), "claim_types")
    query = str(request.get("query") or "").strip()
    limit = _limit(request.get("limit"))

    rows: list[dict[str, Any]] = []
    scanned = 0
    with organization_scope(organization=organization):
        actor = _bound_actor(
            organization,
            actor_ref=request.get("requested_by"),
            purpose="knowledge_inputs:read:accepted_fact",
            request_id=request.get("request_id"),
        )
        cursor = ""
        started = time.monotonic()
        scan_complete = False
        for page_number in range(1, MAX_ACCEPTED_SCAN_PAGES + 1):
            page = browse_accepted_page(
                actor.context(f"accepted:{page_number}", write=False),
                query=query,
                page_size=ACCEPTED_PAGE_SIZE,
                cursor=cursor,
            )
            claims = page.get("claims") or []
            for index, claim in enumerate(claims):
                scanned += 1
                if claim.get("object_type") not in object_types:
                    continue
                if claim.get("claim_type") not in claim_types:
                    continue
                rows.append(dict(claim))
                if len(rows) >= limit:
                    break
            cursor = str((page.get("pagination") or {}).get("next_cursor") or "")
            if len(rows) >= limit or not cursor:
                scan_complete = not cursor and (not claims or index == len(claims) - 1)
                break
        return _bound_read_result(actor.context("result", write=False), request, rows, scanned, scan_complete, started)


def _current_briefs(
    organization: Organization,
    *,
    brief_ref: str,
    limit: int,
) -> list[Brief]:
    """The current revision of each of this organization's live briefs.

    "Live" is the catalog's rule, applied here rather than re-invented: the brief
    is pinned to its playbook's current revision and that playbook is active. A
    brief pinned to a superseded playbook revision describes a motion framework
    that no longer exists.
    """

    alias = current_tenant_db_alias()
    newest = (
        Brief.objects.using(alias)
        .filter(organization_id=organization.id, brief_ref=OuterRef("brief_ref"))
        .order_by("-revision", "-id")
        .values("id")[:1]
    )
    rows = (
        Brief.objects.using(alias)
        .filter(
            organization_id=organization.id,
            id=Subquery(newest),
            playbook__organization_id=organization.id,
            playbook_revision_ref=F("playbook__revision"),
            playbook__status=Playbook.Status.ACTIVE,
        )
        .select_related("playbook")
        .order_by("-created_at", "-id")
    )
    if brief_ref:
        try:
            identity = uuid.UUID(brief_ref)
        except (TypeError, ValueError) as exc:
            raise KnowledgeInputBindingRefused("brief_ref must be a brief UUID") from exc
        rows = rows.filter(brief_ref=identity)
    return list(rows[:limit])


def read_grounded_brief(request: Mapping[str, Any]) -> Mapping[str, Any]:
    """Governed motion briefs, with the providers their sources are grounded in.

    A brief's grounding is declared, not inferred: its pinned playbook names one
    ``PlaybookSourceBinding`` per slot, and each of those names a source. The
    source is resolved by ``wiki._binding_citation`` -- the same resolver the wiki
    page uses -- so a citation's type is the provider key of the record the
    accepted claim was drawn from, and a source nothing cites yet resolves to
    ``declared_reference`` and grounds nothing.

    A brief is returned only when **all** of its resolved grounding is inside the
    binding's ``grounding_provider_keys`` and ``object_types``. A brief grounded
    partly outside is omitted rather than returned with its outside grounding
    silently dropped: the row a client receives either reports a brief's grounding
    truthfully or is not sent. Because the boundary declares those object types
    against those providers (``OutputBindingDeclaration.validate``), a binding
    whose grant covers a provider only partly covers this rule exactly.

    No service lists briefs. The two tables read here are immutable, org-scoped
    and carry no per-member grant, so the read is a bounded org-scoped query --
    the same shape the catalog's document reader performs -- and every citation in
    it goes through the store's canonical resolver.
    """

    organization = _organization(request.get("organization_id"))
    object_types = set(_key_list(request.get("object_types"), "object_types"))
    grounding_providers = set(
        _key_list(request.get("grounding_provider_keys"), "grounding_provider_keys")
    )
    brief_ref = str(request.get("brief_ref") or "").strip()
    limit = _limit(request.get("limit"))

    rows: list[dict[str, Any]] = []
    with organization_scope(organization=organization):
        actor = _bound_actor(
            organization,
            actor_ref=request.get("requested_by"),
            purpose="knowledge_inputs:read:grounded_brief",
            request_id=request.get("request_id"),
        )
        context = actor.context("briefs", write=False)
        started = time.monotonic()
        alias = current_tenant_db_alias()
        with transaction.atomic(using=alias):
            _bind_database_scope(context, using=alias)
            briefs = _current_briefs(organization, brief_ref=brief_ref, limit=MAX_BRIEF_SCAN + 1)
            scan_complete = len(briefs) <= MAX_BRIEF_SCAN
            briefs = briefs[:MAX_BRIEF_SCAN]
            citations_by_playbook: dict[Any, list[dict[str, Any]]] = {}
            for brief in briefs:
                if brief.playbook_id in citations_by_playbook:
                    continue
                bindings = list(
                    PlaybookSourceBinding.objects.using(alias)
                    .filter(
                        organization_id=organization.id,
                        playbook_id=brief.playbook_id,
                    )
                    .order_by("slot_key", "id")[:MAX_SLOTS]
                )
                citations_by_playbook[brief.playbook_id] = [
                    {
                        "slot_key": binding.slot_key,
                        "source_ref": binding.source_ref,
                        **_binding_citation(
                            context, using=alias, source_ref=binding.source_ref, include_object_type=True
                        ),
                    }
                    for binding in bindings
                ]
            scanned = 0
            for brief in briefs:
                scanned += 1
                grounding = citations_by_playbook.get(brief.playbook_id, [])
                if not grounding or any(not citation.get("object_type") for citation in grounding):
                    continue
                provider_keys = {citation["source_type"] for citation in grounding}
                cited_object_types = {citation["object_type"] for citation in grounding}
                if not provider_keys or not provider_keys <= grounding_providers:
                    continue
                if not cited_object_types or not cited_object_types <= object_types:
                    continue
                as_of = max(str(citation["as_of"]) for citation in grounding)
                rows.append(
                    {
                        "brief_ref": str(brief.brief_ref),
                        "revision": brief.revision,
                        # A brief carries no single object type: it is a document
                        # grounded in several. Reported only when the grounding is
                        # unambiguous, so the row never claims a type its evidence
                        # does not have.
                        "object_type": (
                            next(iter(cited_object_types))
                            if len(cited_object_types) == 1
                            else ""
                        ),
                        "claim_type": "",
                        "playbook": {
                            "slug": brief.playbook.slug,
                            "title": brief.playbook.title,
                            "revision": brief.playbook_revision_ref,
                        },
                        "bindings_resolved": dict(brief.bindings_resolved or {}),
                        "adjustments": list(brief.adjustments or []),
                        "approvals_count": len(brief.approvals or []),
                        "grounding_provider_keys": sorted(provider_keys),
                        "grounding_object_types": sorted(cited_object_types),
                        "grounding_sources": [
                            {
                                "slot_key": citation["slot_key"],
                                "provider_key": citation["source_type"],
                                "source_ref": citation["locator"],
                                "as_of": str(citation["as_of"]),
                            }
                            for citation in sorted(
                                grounding, key=lambda row: row["slot_key"]
                            )
                        ],
                        "as_of": as_of,
                        "created_at": brief.created_at.isoformat(),
                    }
                )
                if len(rows) >= limit:
                    break
            return _bound_read_result(context, request, rows, scanned, scan_complete and scanned == len(briefs), started)


def read_typed_relationship(request: Mapping[str, Any]) -> Mapping[str, Any]:
    """Accepted typed edges, both endpoints inside the binding's grant.

    ``lifecycle._visible_relationship_queryset`` is the store's one authority on
    which edges an actor may see: both endpoint projections must be active and
    inside the actor's grants, the evidence revision must still be current and
    authorized, and the reflection dependency rule applies. It is the queryset
    ``views.py`` and ``accepted_claim_detail`` use, so this reader cannot drift
    from the product's edge visibility.

    Both endpoints must also be inside the binding's ``object_types``: an edge to
    a subject the binding does not grant would expose that subject through the
    edge. The row's ``claim_type`` is the evidence revision's, and an edge whose
    evidence claim type is outside the grant is not returned -- the edge's
    meaning is that evidence.
    """

    organization = _organization(request.get("organization_id"))
    object_types = set(_key_list(request.get("object_types"), "object_types"))
    claim_types = set(_key_list(request.get("claim_types"), "claim_types"))
    relationship_types = _key_list(request.get("relationship_types"), "relationship_types")
    limit = _limit(request.get("limit"))

    rows: list[dict[str, Any]] = []
    with organization_scope(organization=organization):
        actor = _bound_actor(
            organization,
            actor_ref=request.get("requested_by"),
            purpose="knowledge_inputs:read:typed_relationship",
            request_id=request.get("request_id"),
        )
        context = actor.context("relationships", write=False)
        alias = current_tenant_db_alias()
        started = time.monotonic()
        with transaction.atomic(using=alias):
            _bind_database_scope(context, using=alias)
            # The binding's allow-lists are applied IN THE STORE, not to its
            # answer: an edge to a subject outside the grant is never read, so a
            # short answer means "nothing else matches", not "the reader dropped
            # rows". The scan is still bounded, and it stops only on exhaustion
            # or on the ceiling -- never on a first page.
            candidates = (
                _visible_relationship_queryset(context)
                .filter(
                    relationship_type__in=relationship_types,
                    source_projection__object_type__in=sorted(object_types),
                    target_projection__object_type__in=sorted(object_types),
                )
                .filter(
                    Q(evidence_revision__isnull=True)
                    | Q(evidence_revision__claim_type__in=sorted(claim_types))
                )
                .select_related("source_projection", "target_projection", "evidence_revision")
                .order_by(
                    "relationship_type", "source_projection_id", "target_projection_id", "id"
                )
            )
            scanned = 0
            scan_complete = False
            while len(rows) < limit and scanned < MAX_RELATIONSHIP_SCAN:
                edges = list(
                    candidates[scanned : scanned + RELATIONSHIP_BATCH_SIZE]
                )
                if not edges:
                    scan_complete = True
                    break
                endpoint_ids = {
                    revision_id
                    for edge in edges
                    for revision_id in (
                        edge.source_projection.current_revision_id,
                        edge.target_projection.current_revision_id,
                    )
                    if revision_id
                }
                revisions = {
                    row.id: row
                    for row in AcceptedKnowledgeRevision.objects.using(alias)
                    .filter(organization_id=organization.id, id__in=endpoint_ids)
                    .select_related("projection", "candidate")
                }
                for edge in edges:
                    if len(rows) >= limit:
                        break
                    scanned += 1
                    source = revisions.get(edge.source_projection.current_revision_id)
                    target = revisions.get(edge.target_projection.current_revision_id)
                    if source is None or target is None:
                        continue
                    if not _accepted_revision_is_authorized(
                        context, source, projection=edge.source_projection
                    ) or not _accepted_revision_is_authorized(
                        context, target, projection=edge.target_projection
                    ):
                        continue
                    evidence = edge.evidence_revision
                    evidence_claim_type = str(getattr(evidence, "claim_type", "") or "")
                    rows.append(
                        {
                            "relationship_id": str(edge.id),
                            "relationship_type": edge.relationship_type,
                            "object_type": edge.source_projection.object_type,
                            "claim_type": evidence_claim_type,
                            "source": {
                                "projection_id": str(edge.source_projection_id),
                                "claim_id": str(source.id),
                                "object_type": edge.source_projection.object_type,
                                "subject_ref": edge.source_projection.subject_ref,
                                "text": _workspace_revision_text(source),
                            },
                            "target": {
                                "projection_id": str(edge.target_projection_id),
                                "claim_id": str(target.id),
                                "object_type": edge.target_projection.object_type,
                                "subject_ref": edge.target_projection.subject_ref,
                                "text": _workspace_revision_text(target),
                            },
                            "evidence_revision_id": (
                                str(edge.evidence_revision_id)
                                if edge.evidence_revision_id
                                else None
                            ),
                            "as_of": source.as_of.isoformat(),
                            "valid_until": (
                                source.valid_until.isoformat()
                                if source.valid_until is not None
                                else None
                            ),
                        }
                    )
            if not scan_complete and not candidates[scanned:scanned + 1].exists():
                scan_complete = True
            return _bound_read_result(context, request, rows, scanned, scan_complete, started)


# --- outcome observers -----------------------------------------------------


def _observe(observer_key: str, envelope: Mapping[str, Any]) -> Mapping[str, Any]:
    """Record one authoritative terminal outcome; never activates knowledge.

    ``knowledge_registry.observe_outcome`` is checked first by
    ``lifecycle.observe_outcome`` itself, which refuses an observer contract the
    organization has not enabled and a version that does not match. The stored
    row is append-only and idempotent on its key, and the registry's own
    ``activates_knowledge`` stays ``False``.
    """

    declared = str(envelope.get("observer_key") or "").strip().lower()
    if declared and declared != observer_key:
        raise KnowledgeInputBindingRefused(
            f"this adapter records '{observer_key}' outcomes, not '{declared}'"
        )
    organization = _organization(envelope.get("organization_id"))
    authoritative_outcome_ref = _text(
        envelope.get("authoritative_outcome_ref"),
        "authoritative_outcome_ref",
        max_length=512,
    )
    idempotency_key = _text(
        envelope.get("idempotency_key"), "idempotency_key", max_length=255
    )
    payload = envelope.get("payload")
    if not isinstance(payload, Mapping):
        raise KnowledgeInputBindingRefused("payload must be an object")
    occurred_at = _moment(envelope.get("occurred_at"), "occurred_at")
    observed_at = (
        _moment(envelope.get("observed_at"), "observed_at")
        if envelope.get("observed_at")
        else None
    )
    subject = envelope.get("subject")
    if subject is not None and not isinstance(subject, Mapping):
        raise KnowledgeInputBindingRefused("subject must be an object")
    execution = envelope.get("execution")
    if execution is not None and not isinstance(execution, Mapping):
        raise KnowledgeInputBindingRefused("execution must be an object")
    evidence_refs = envelope.get("evidence_refs") or ()
    if isinstance(evidence_refs, (str, bytes)) or not isinstance(evidence_refs, Sequence):
        raise KnowledgeInputBindingRefused("evidence_refs must be a list of evidence references")

    with organization_scope(organization=organization):
        actor = _bound_actor(
            organization,
            actor_ref=envelope.get("requested_by") or envelope.get("actor_id"),
            purpose=f"knowledge_inputs:outcome:{observer_key}"[:255],
            request_id=envelope.get("request_id"),
        )
        observation = observe_outcome(
            actor.context("observe", write=True),
            registry=knowledge_registry,
            configuration=_registry_configuration(organization.id),
            observer_key=observer_key,
            authoritative_outcome_ref=authoritative_outcome_ref,
            idempotency_key=_store_idempotency_key("outcome", observer_key, idempotency_key),
            occurred_at=occurred_at,
            payload=dict(payload),
            action_receipt_ref=str(envelope.get("action_receipt_ref") or "")[:512],
            context_receipt_ref=str(envelope.get("context_receipt_ref") or "")[:512],
            subject=dict(subject or {}),
            observation_kind=str(envelope.get("observation_kind") or "").strip()[:120],
            execution=dict(execution or {}),
            correlation_id=str(envelope.get("correlation_id") or "").strip()[:255],
            causation_id=str(envelope.get("causation_id") or "").strip()[:255],
            observed_at=observed_at,
            evidence_refs=[dict(row) for row in evidence_refs if isinstance(row, Mapping)],
        )
    return {
        "outcome_ref": observation["observation_id"],
        "observation_id": observation["observation_id"],
        "observer_key": observer_key,
        "authoritative_ledger": observation["authoritative_ledger"],
        "authoritative_outcome_ref": observation["authoritative_outcome_ref"],
        "activates_knowledge": False,
        "receipt": dict(observation["receipt"]),
    }


def observe_integration_sync_outcome(envelope: Mapping[str, Any]) -> Mapping[str, Any]:
    """The ``integration_sync_outcome`` observer contract."""

    return _observe("integration_sync_outcome", envelope)


def observe_research_run_outcome(envelope: Mapping[str, Any]) -> Mapping[str, Any]:
    """The ``research_run_outcome`` observer contract."""

    return _observe("research_run_outcome", envelope)


#: One adapter per outcome observer contract this build registers. An observer
#: with no entry here stays unwired and the port refuses it by name.
OUTCOME_OBSERVERS: Mapping[str, Any] = {
    "integration_sync_outcome": observe_integration_sync_outcome,
    "research_run_outcome": observe_research_run_outcome,
}

OUTPUT_READERS: Mapping[str, Any] = {
    "accepted_fact": read_accepted_fact,
    "grounded_brief": read_grounded_brief,
    "typed_relationship": read_typed_relationship,
}


def register_knowledge_input_ports() -> tuple[str, ...]:
    """Register every port the knowledge-input boundary needs, idempotently.

    Called from ``OrganizationKnowledgeConfig.ready()``. Keyed registries, so a
    repeated ``ready()`` replaces each entry and never doubles it. Returns the
    governed output kinds registered, so a caller (or a test) can state what this
    process wired rather than assume it.
    """

    from knowledge_inputs import ports

    ports.register_intake_delivery(deliver_intake)
    for kind, reader in OUTPUT_READERS.items():
        ports.register_output_reader(kind, reader)
    for observer_key, observer in OUTCOME_OBSERVERS.items():
        ports.register_outcome_observer(observer_key, observer)
    return tuple(sorted(OUTPUT_READERS))


__all__ = [
    "ACCEPTED_PAGE_SIZE",
    "INTAKE_COMPILER_KEY",
    "INTAKE_COMPILER_VERSION",
    "KnowledgeInputBindingError",
    "KnowledgeInputBindingRefused",
    "MAX_ACCEPTED_SCAN_PAGES",
    "OUTCOME_OBSERVERS",
    "OUTPUT_READERS",
    "deliver_intake",
    "observe_integration_sync_outcome",
    "observe_research_run_outcome",
    "read_accepted_fact",
    "read_grounded_brief",
    "read_typed_relationship",
    "register_knowledge_input_ports",
]
