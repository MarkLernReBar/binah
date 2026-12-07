"""Authority verification precedes bounded, lossless delivery of one source composition."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import TypedDict

from django.db.models import (
    Case,
    CharField,
    F,
    Func,
    IntegerField,
    JSONField,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Length, Substr, Trim
from django.db.models.lookups import Exact, In
from django.utils import timezone as django_timezone
from rest_framework.renderers import JSONRenderer

from . import wiki_catalog_contracts as wire
from ._wiki_catalog_documents import (
    Root,
    native_rows,
    read_article_content,
    read_document_window,
    root,
    unavailable,
    verify_article,
    verify_document,
)
from ._wiki_catalog_entity_window import claim_members
from ._wiki_catalog_identity_refs import checkpoint_key, public_key, semantic_key
from ._wiki_catalog_sources import (
    BATCH,
    TEXT_BLOCK,
    Budget,
    CatalogChanged,
    ClaimMeta,
    ClaimProgress,
    CompletedNativeProof,
    DeliveryProgress,
    RoleBinding,
    RoleResolution,
    RoleTextProgress,
    Scalar,
    Selector,
    VerificationProgress,
    VerifiedPage,
    claim_metadata,
    digest,
    earlier,
    identity_rows,
    json_kind,
    member_digest,
    operation_proofs,
    require_fresh,
    safe_array_length,
    scalar,
    scoped,
    verify_claim,
)
from .brain_ontology import OntologyError, is_current, normalize_role_entry
from .models import AcceptedKnowledgeRevision, BrainClaim, BrainPage, BrainPageRevision
from .services import KnowledgeNotFound, KnowledgeRequestContext, KnowledgeServiceError


class FrozenIdentity(wire.Closed):
    element_kind: str | None
    identity_kind: str | None
    identity_length: int | None
    identity_prefix: str | None
    source_ref: str | None
    observed_at: str | None
    confidence: str | None
    source_kind: str | None
    observed_kind: str | None
    confidence_kind: str | None
    text_kind: str | None

    def recorded_fields(self) -> tuple[str, datetime, str]:
        if self.text_kind != "string":
            unavailable()
        if (self.source_kind, self.observed_kind, self.confidence_kind) != ("string",) * 3:
            unavailable()
        if self.source_ref is None or self.observed_at is None or self.confidence is None:
            unavailable()
        if len(self.source_ref) > 512 or len(self.observed_at) > 64 or len(self.confidence) > 10:
            unavailable()
        try:
            return self.source_ref, datetime.fromisoformat(self.observed_at), self.confidence
        except (TypeError, ValueError):
            unavailable()

    def identity(self) -> uuid.UUID:
        if (
            self.element_kind != "object"
            or self.identity_kind != "string"
            or self.identity_length != 36
            or self.identity_prefix is None
        ):
            unavailable()
        try:
            return uuid.UUID(self.identity_prefix)
        except ValueError:
            unavailable()


@dataclass(frozen=True)
class WindowMaterial:
    displayed_revision: wire.RevisionRef
    content: wire.Content
    properties: list[wire.DocumentSlot]
    complete: bool


def statement_expression():
    choices = []
    for key in ("text", "summary", "statement", "value", "name", "title"):
        field = KeyTextTransform(key, "payload")
        condition = In(json_kind(KeyTransform(key, "payload")), ["string", "number"])
        choices.append(When(condition & ~Exact(Trim(field), Value("")), then=Trim(field)))
    return Case(*choices, default=F("projection__subject_ref"), output_field=CharField())


def canonical_verify(
    context: KnowledgeRequestContext,
    progress: VerificationProgress,
    budget: Budget,
    *,
    members: list[ClaimMeta] | None = None,
    evidence: dict[uuid.UUID, list[uuid.UUID] | None] | None = None,
    project_roles: bool = True,
) -> VerifiedPage | None:
    key = progress.selector.page_key
    progress.digest = progress.digest or digest(["accepted_set.v1", key])
    if progress.stage == "members":
        proofs = operation_proofs(context)
        pending = proofs.pending_page(progress) if proofs is not None else None
        retained = None
        if proofs is not None and pending is not None:
            retained = pending.read_members or proofs.page_reads.get(
                proofs.key("current_page_members.v1", key)
            )
            if retained is not None:
                if retained.binding != proofs.key("current_page_members.v1", key):
                    raise CatalogChanged("Member material belongs to another read")
                pending.read_members = retained
                proofs.member_material_hits += 1
                for meta in retained.members:
                    require_fresh(earlier(meta.current_deadline, meta.retention_until))
        shared = members is not None and not progress.after and not progress.count
        batch: Iterable[ClaimMeta]
        if shared and members is not None:
            if not budget.take(len(members)):
                budget.rows = 0
                return None
            batch = members
        elif retained is not None and budget.candidate_batches is None:
            # Match claim_members' logical batching and after-cursor, even though
            # the complete enumeration was read earlier in this operation.
            def retained_batch() -> Iterator[ClaimMeta]:
                remaining = [meta for meta in retained.members if str(meta.id) > progress.after]
                offset = 0
                while offset < len(remaining) and budget.rows:
                    limit = min(BATCH, max(1, budget.rows // 2))
                    window = remaining[offset:offset + limit]
                    budget.take(len(window))
                    yield from window
                    offset += len(window)
            batch = retained_batch()
        elif budget.candidate_batches is not None:
            batch = claim_members(
                context, Selector(page_key=key), progress.after, budget, progress=progress
            )
        else:
            batch = claim_members(context, Selector(page_key=key), progress.after, budget)
        for meta in batch:
            revision_id = meta.id
            progress.claim = progress.claim or ClaimProgress(revision_id=revision_id)
            visible, expiry = verify_claim(
                context,
                progress.claim,
                budget,
                metadata=meta,
                evidence=evidence.get(meta.source_revision_id) if evidence is not None else None,
            )
            progress.recheck_after = earlier(progress.recheck_after, expiry)
            if visible is None:
                return None
            if visible:
                proofs = operation_proofs(context)
                if proofs is not None:
                    proofs.pending_page(progress).members[meta.id] = meta
                if project_roles:
                    locator_bytes = len((meta.brain_page_ref or "").encode("utf-8"))
                    if budget.expired() or budget.text_bytes < locator_bytes:
                        return None
                    budget.text_bytes -= locator_bytes
                    if meta.kind in ("account", "company") and meta.brain_page_kind is not None:
                        # The role state carries its evaluation instant, so it exists
                        # only for a member that names a native page: a set with no
                        # such locator keeps a cursor that does not depend on the clock.
                        if progress.role_resolution is None:
                            progress.role_resolution = RoleResolution()
                        collect_role_binding(progress.role_resolution, meta)
                progress.first_id = progress.first_id or revision_id
                progress.digest = member_digest(
                    progress.digest, progress.count, revision_id, meta.payload_hash
                )
                progress.count += 1
            progress.after = str(revision_id)
            progress.claim = None
        if not budget.rows:
            return None
        progress.stage = "selected"
    if not progress.first_id:
        unavailable()
    full_hash = digest([progress.digest, progress.count])
    current = wire.AcceptedSet(
        page_key=public_key(key, progress.first_id),
        current_revision_ids=[],
        revision_set_hash=full_hash,
        truncated=True,
    )
    displayed: wire.RevisionRef = current
    selected_id = progress.first_id
    requested = progress.selector.revision
    if isinstance(requested, wire.AcceptedClaim):
        progress.claim = progress.claim or ClaimProgress(
            revision_id=requested.revision_id, historical=True
        )
        visible, expiry = verify_claim(context, progress.claim, budget)
        progress.recheck_after = earlier(progress.recheck_after, expiry)
        if visible is None:
            return None
        selected = claim_metadata(context, requested.revision_id, historical=True)
        current_member = (
            identity_rows(context).filter(projection_id=selected.projection_id, _key=key).exists()
            if selected
            else False
        )
        if not visible or not current_member:
            unavailable()
        selected_id, displayed = requested.revision_id, requested
    elif requested is not None and (
        not isinstance(requested, wire.AcceptedSet)
        or requested.revision_set_hash != full_hash
        or semantic_key(context, requested.page_key) != key
    ):
        unavailable()
    overlay = (
        progress.role_resolution
        if project_roles and not isinstance(requested, wire.AcceptedClaim)
        else None
    )
    if overlay is not None and not resolve_role_binding(
        context, overlay, progress, budget
    ):
        return None
    return VerifiedPage(
        roles=overlay.roles or None if overlay else None,
        role_provenance=overlay.provenance if overlay else None,
        selector=progress.selector,
        page_key=key,
        authority="accepted_claims",
        root_id=progress.first_id,
        selected_id=selected_id,
        current_id=progress.first_id,
        current_revision=current,
        displayed_revision=displayed,
        member_count=progress.count,
        composition_hash=full_hash,
        recheck_after=progress.recheck_after,
    )


def collect_role_binding(state: RoleResolution, meta: ClaimMeta) -> None:
    """Only a visible, verified identity member contributes an explicit locator."""
    if meta.kind not in ("account", "company") or meta.brain_page_kind is None:
        return
    if (
        meta.brain_page_kind != "string"
        or not meta.brain_page_length
        or meta.brain_page_length > 200
        or not meta.brain_page_ref
        or meta.brain_page_ref.strip() != meta.brain_page_ref
    ):
        state.invalid = True
        return
    binding = RoleBinding(
        accepted_revision_id=meta.id,
        source_revision_id=meta.source_revision_id,
        source_ref=meta.source_ref,
        slug=meta.brain_page_ref,
    )
    if state.binding is not None and state.binding.slug != binding.slug:
        state.invalid = True
    elif state.binding is None:
        state.binding = binding


def role_interval_wire(value: str | None) -> str | None:
    """Serialize an ontology-validated bound using its naive-as-UTC meaning."""
    if value is None:
        return None
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()


def resolve_role_binding(
    context: KnowledgeRequestContext,
    state: RoleResolution,
    parent: VerificationProgress,
    budget: Budget,
) -> bool:
    """Finish one verified member set's optional native bridge using its original allowance."""
    if state.complete:
        return True
    if state.invalid or state.binding is None:
        state.complete = True
        return True
    if budget.expired():
        return False
    if state.native is None:
        # The caller charged this logical page. Dependencies share its page slot,
        # just like claim lineage; charging again would starve pages=1 resumes.
        if not budget.take():
            return False
        target = (
            scoped(BrainPage, context)
            .filter(
                slug=state.binding.slug,
                status="accepted",
                page_type__in=("company", "account"),
            )
            .values_list("id", flat=True)
            .first()
        )
        if target is None:
            state.complete = True
            return True
        state.native = VerificationProgress(
            selector=Selector(page_key=f"brain:{target}")
        )
    nested = state.native
    # This new checkpoint slot is deliberately encoded here: the existing codec
    # only visits declared reader slots, and a redirect may contain a long identity.
    nested.selector.page_key = checkpoint_key(nested.selector.page_key, restore=True)
    try:
        page = verify_page(context, nested, budget, project_roles=False)
    except KnowledgeNotFound:
        state.complete = True
        return True
    finally:
        parent.recheck_after = earlier(parent.recheck_after, nested.recheck_after)
    if page is None:
        nested.selector.page_key = checkpoint_key(
            nested.selector.page_key, restore=False
        )
        return False
    parent.recheck_after = earlier(parent.recheck_after, page.recheck_after)
    if page.authority != "native_brain" or page.alias_from:
        state.complete = True
        return True
    if budget.expired() or not budget.take():
        return False
    info = verified_native_root(context, page) or root(context, Selector(page_key=page.page_key))
    for index in range(state.role_after, len(info.roles or [])):
        raw = info.roles[index]
        # Charge the stored role in scalar windows, just like native content.
        # The enclosing read's library fingerprint invalidates this checkpoint on
        # any role mutation; never combine bytes from different library versions.
        expression = KeyTextTransform(str(index), F("roles"))
        while True:
            if budget.expired():
                return False
            before = budget.text_bytes
            fragment = scalar(
                native_rows(context, info.id), expression, state.role_text.offset, budget
            )
            if fragment is None:
                return False
            state.role_text.offset += len(fragment.fragment)
            state.role_text.processed_bytes += before - budget.text_bytes
            if state.role_text.offset == fragment.total:
                break
        state.role_after = index + 1
        state.role_text = RoleTextProgress()
        try:
            normalized = normalize_role_entry(raw)
        except (OntologyError, TypeError, ValueError):
            continue
        if "source_ref" not in raw:
            normalized.pop("source_ref", None)
        for bound in ("valid_from", "valid_to"):
            normalized[bound] = role_interval_wire(normalized[bound])
        role = wire.CatalogRole.model_validate(normalized)
        for value in (role.valid_from, role.valid_to):
            if value:
                transition = datetime.fromisoformat(value)
                transition = (
                    transition
                    if transition.tzinfo
                    else transition.replace(tzinfo=timezone.utc)
                )
                if transition > state.evaluated_at:
                    parent.recheck_after = earlier(parent.recheck_after, transition)
        if (
            role.status == "accepted"
            and role.role != "unknown"
            and is_current(normalized, now=state.evaluated_at)
        ):
            state.roles.append(role)
    if state.roles:
        state.provenance = wire.RoleProvenance(
            accepted_revision_id=state.binding.accepted_revision_id,
            source_revision_id=state.binding.source_revision_id,
            source_ref=state.binding.source_ref,
            native_page_id=page.root_id,
            native_revision=page.current_revision,
        )
    state.complete = True
    return True


class FrozenDistinctIds(Func):
    output_field = IntegerField()
    template = """(SELECT count(DISTINCT lower(replace(replace(
        translate(item ->> 'id', '-{}', ''), 'urn:', ''), 'uuid:', '')))::integer
        FROM jsonb_array_elements(CASE WHEN jsonb_typeof(%(expressions)s) = 'array'
        THEN %(expressions)s ELSE '[]'::jsonb END) AS item)"""


class FrozenMetadata(Func):
    output_field = JSONField()
    template = """(SELECT COALESCE(jsonb_agg(jsonb_build_object(
        'element_kind', jsonb_typeof(item), 'identity_kind', jsonb_typeof(item -> 'id'),
        'identity_length', length(item ->> 'id'), 'identity_prefix', left(item ->> 'id', 37),
        'source_ref', left(item ->> 'source_ref', 513),
        'observed_at', left(item ->> 'observed_at', 65),
        'confidence', left(item ->> 'confidence', 11),
        'source_kind', jsonb_typeof(item -> 'source_ref'),
        'observed_kind', jsonb_typeof(item -> 'observed_at'),
        'text_kind', jsonb_typeof(item -> 'text'),
        'confidence_kind', jsonb_typeof(item -> 'confidence')
        ) ORDER BY ordinal), '[]'::jsonb)
        FROM jsonb_array_elements(%(expressions)s) WITH ORDINALITY AS frozen(item, ordinal)
        WHERE ordinal BETWEEN %(start)s AND %(end)s)"""


@dataclass
class NativeInputs:
    """Bounded observations for validators; no completed page authority."""

    live: dict[uuid.UUID, NativeLineageMember] = field(default_factory=dict)
    live_after: str = ""
    live_complete: bool = False
    lengths: dict[uuid.UUID, int] = field(default_factory=dict)
    frozen: dict[tuple[uuid.UUID, int], FrozenIdentity] = field(default_factory=dict)
    text: dict[tuple[uuid.UUID, int, int], NativeTextInput] = field(default_factory=dict)


class NativeLineageMember(wire.Closed):
    id: uuid.UUID
    source_revision_id: uuid.UUID | None
    status: str
    source_ref: str
    observed_at: datetime
    confidence: str


@dataclass(frozen=True)
class NativeTextInput:
    current: Scalar
    frozen: Scalar | None
    maximum: int


def native_inputs(context: KnowledgeRequestContext, page_id: uuid.UUID) -> NativeInputs | None:
    proofs = operation_proofs(context)
    if proofs is None:
        return None
    return proofs.native_inputs.setdefault(proofs.key("native_inputs.v1", str(page_id)), NativeInputs())


def input_count(context: KnowledgeRequestContext, *, hit: bool) -> None:
    proofs = operation_proofs(context)
    if proofs is not None:
        if hit:
            proofs.native_input_hits += 1
        else:
            proofs.native_input_acquisitions += 1


def frozen_metadata(
    context: KnowledgeRequestContext,
    revision_id: uuid.UUID,
    ordinal: int,
    limit: int,
    budget: Budget,
    *, page_id: uuid.UUID | None = None,
) -> list[FrozenIdentity]:
    limit = min(BATCH, limit, budget.rows)
    if not limit:
        return []
    material = native_inputs(context, page_id) if page_id is not None else None
    length = material.lengths.get(revision_id) if material else None
    count = min(limit, max(0, length - ordinal)) if length is not None else limit
    if material is not None and count and all((revision_id, n) in material.frozen for n in range(ordinal, ordinal + count)):
        members = [material.frozen[revision_id, n] for n in range(ordinal, ordinal + count)]
        budget.take(len(members))
        input_count(context, hit=True)
        return members
    input_count(context, hit=False)
    row = (
        scoped(BrainPageRevision, context)
        .filter(id=revision_id)
        .annotate(
            members=FrozenMetadata(
                Case(
                    When(Exact(json_kind(F("claims")), Value("array")), then=F("claims")),
                    default=Value([], output_field=JSONField()),
                    output_field=JSONField(),
                ),
                start=ordinal + 1,
                end=ordinal + limit,
            )
        )
        .values_list("members", flat=True)
        .get()
    )
    if not row:
        raise CatalogChanged("Library changed; refresh the read")
    budget.take(len(row))
    members = [FrozenIdentity.model_validate(item) for item in row]
    for member in members:
        member.identity()
    if material is not None:
        for n, member in enumerate(members, ordinal):
            material.frozen[revision_id, n] = member
    return members


class NativeMember(wire.Closed):
    id: uuid.UUID
    source_ref: str
    observed_at: datetime
    confidence: str


def native_members(
    context: KnowledgeRequestContext, page_id: uuid.UUID, after: str, budget: Budget
) -> Iterator[NativeMember]:
    rows = scoped(BrainClaim, context).filter(page_id=page_id, status="accepted")
    while budget.rows:
        window = rows.filter(id__gt=after) if after else rows
        material = native_inputs(context, page_id)
        limit = min(BATCH, max(1, budget.rows // 2))
        if material is not None and material.live_complete:
            batch = [item.model_dump(include=set(NativeMember.model_fields)) for identity, item in sorted(material.live.items())
                     if item.status == "accepted" and (not after or identity > uuid.UUID(after))][:limit]
            input_count(context, hit=True)
        else:
            batch = list(window.order_by("id").values(*NativeMember.model_fields)[:limit])
            input_count(context, hit=False)
        if not batch:
            return
        budget.take(len(batch))
        for item in batch:
            yield NativeMember.model_validate(item)
        after = str(batch[-1]["id"])


def native_lineage(
    context: KnowledgeRequestContext, info: Root, progress: VerificationProgress, budget: Budget
) -> bool:
    material = native_inputs(context, info.id)
    if progress.stage == "members":
        progress.stage = "claims"
    if progress.stage == "claims":
        # An unfunded slice cannot prove that every claim's lineage was checked.
        if budget.rows <= 0:
            return False
        rows = scoped(BrainClaim, context).filter(
            page_id=info.id, page__organization_id=context.organization_id
        )
        if progress.after:
            rows = rows.filter(id__gt=progress.after)
        batch = list(
            rows.order_by("id").values(*NativeLineageMember.model_fields)[
                : min(BATCH, budget.rows)
            ]
        )
        input_count(context, hit=False)
        if material is not None and material.live_after == progress.after:
            observed = [NativeLineageMember.model_validate(item) for item in batch]
            material.live.update((item.id, item) for item in observed)
            material.live_after = str(observed[-1].id) if observed else progress.after
            material.live_complete = len(batch) < min(BATCH, budget.rows)
        for item in batch:
            budget.take()
            progress.count += 1
            if item["source_revision_id"]:
                if progress.source_id or item["status"] != "accepted":
                    unavailable()
                progress.source_id = item["source_revision_id"]
            progress.after = str(item["id"])
        if len(batch) == min(BATCH, len(batch) + budget.rows) and batch:
            return False
        progress.stage, progress.after, progress.count = "histories", "0", progress.count
    while progress.stage == "histories" and budget.rows:
        rows = scoped(BrainPageRevision, context).filter(
            page_id=info.id, page__organization_id=context.organization_id
        )
        if progress.active_id is None:
            if not budget.take():
                return False
            item = (
                rows.filter(version__gt=int(progress.after or 0))
                .order_by("version", "id")
                .annotate(
                    array_kind=json_kind(F("claims")),
                    array_length=safe_array_length(F("claims")),
                    distinct_ids=FrozenDistinctIds(F("claims")),
                )
                .values("id", "version", "array_kind", "array_length", "distinct_ids")
                .first()
            )
            input_count(context, hit=False)
            if item is None:
                progress.stage, progress.after, progress.ordinal = "native_hash", "", 0
                return True
            if item["array_kind"] != "array" or item["array_length"] != item["distinct_ids"]:
                unavailable()
            if material is not None:
                material.lengths[item["id"]] = item["array_length"]
            progress.active_id, progress.latest_id = item["id"], item["id"]
            progress.after = str(item["version"])
        if material is not None and progress.active_id in material.lengths:
            length = material.lengths[progress.active_id]
            input_count(context, hit=True)
        else:
            length = rows.filter(id=progress.active_id).annotate(n=safe_array_length(F("claims"))).values_list("n", flat=True).get()
            input_count(context, hit=False)
        while progress.ordinal < length:
            if budget.rows < 2:
                return False
            batch = frozen_metadata(
                context, progress.active_id, progress.ordinal, budget.rows // 2, budget, page_id=info.id
            )
            if material is not None and material.live_complete:
                claims = {item.identity(): material.live[item.identity()].source_revision_id
                          for item in batch if item.identity() in material.live}
                input_count(context, hit=True)
            else:
                claims = dict(
                    scoped(BrainClaim, context)
                    .filter(
                        id__in=[item.identity() for item in batch],
                        page_id=info.id,
                        page__organization_id=context.organization_id,
                    )
                    .values_list("id", "source_revision_id")
                )
            budget.take(len(claims))
            for item in batch:
                claim_id = item.identity()
                if claim_id not in claims or (
                    claims[claim_id] is not None and claims[claim_id] != progress.source_id
                ):
                    unavailable()
                progress.ordinal += 1
        progress.active_id, progress.ordinal = None, 0
    return progress.stage == "native_hash"


def native_scalar(
    context: KnowledgeRequestContext, info: Root, progress: VerificationProgress,
    rows: QuerySet[BrainPage] | QuerySet[BrainClaim], expression: F, budget: Budget,
) -> Scalar | None:
    material = native_inputs(context, info.id)
    revision = progress.latest_id
    ordinal = -1
    if material is None or revision is None:
        return scalar(rows, expression, progress.offset, budget)
    if progress.field != 1:
        ordinal = next((n for (rev, n), item in material.frozen.items()
                        if rev == revision and item.identity() == progress.active_id), -2)
        if ordinal == -2:
            return scalar(rows, expression, progress.offset, budget)
    maximum = min(TEXT_BLOCK, budget.text_bytes // 6)
    if maximum < 1 or not budget.take():
        return None
    if (
        ordinal >= 0
        and progress.offset == 0
        and (revision, ordinal, 0) not in material.text
    ):
        claim_texts = dict(
            scoped(BrainClaim, context)
            .filter(page_id=info.id, status="accepted")
            .annotate(_len=Length("text"))
            .filter(_len__lte=maximum)
            .values_list("id", "text")
        )
        rev_claims = (
            scoped(BrainPageRevision, context)
            .filter(id=revision, page_id=info.id)
            .values_list("claims", flat=True)
            .first()
        )
        if isinstance(rev_claims, list):
            for (rev_id, n), frozen_item in material.frozen.items():
                if rev_id != revision or (revision, n, 0) in material.text:
                    continue
                c_text = claim_texts.get(frozen_item.identity())
                f_obj = rev_claims[n] if 0 <= n < len(rev_claims) else None
                f_text = f_obj.get("text") if isinstance(f_obj, dict) else None
                if (
                    isinstance(c_text, str)
                    and isinstance(f_text, str)
                    and len(c_text) <= maximum
                    and len(f_text) <= maximum
                ):
                    material.text[revision, n, 0] = NativeTextInput(
                        Scalar(fragment=c_text, total=len(c_text)),
                        Scalar(fragment=f_text, total=len(f_text)),
                        maximum,
                    )
    cached_text = material.text.get((revision, ordinal, progress.offset))
    if cached_text is not None and cached_text.maximum >= maximum:
        input_count(context, hit=True)
        budget.text_bytes -= len(JSONRenderer().render(cached_text.current.fragment)) - 2
        return cached_text.current
    frozen_expression = F("body") if ordinal == -1 else KeyTextTransform("text", KeyTransform(str(ordinal), F("claims")))
    frozen = scoped(BrainPageRevision, context).filter(id=revision, page_id=info.id).annotate(
        fragment=Substr(frozen_expression, progress.offset + 1, maximum), total=Length(frozen_expression))
    row = rows.annotate(
        fragment=Substr(expression, progress.offset + 1, maximum), total=Length(expression),
        frozen_fragment=Subquery(frozen.values("fragment")[:1]),
        frozen_total=Subquery(frozen.values("total")[:1]),
    ).values("fragment", "total", "frozen_fragment", "frozen_total").first()
    if row is None:
        unavailable()
    current = Scalar(fragment=row["fragment"], total=row["total"])
    frozen_value = Scalar(fragment=row["frozen_fragment"], total=row["frozen_total"]) if row["frozen_fragment"] is not None else None
    material.text[revision, ordinal, progress.offset] = NativeTextInput(current, frozen_value, maximum)
    input_count(context, hit=False)
    budget.text_bytes -= len(JSONRenderer().render(current.fragment)) - 2
    return current


def retained_text(
    context: KnowledgeRequestContext, page_id: uuid.UUID, revision: uuid.UUID,
    ordinal: int, offset: int, maximum: int,
) -> NativeTextInput | None:
    material = native_inputs(context, page_id)
    if material is None:
        return None
    for (rev, number, start), value in material.text.items():
        if rev != revision or number != ordinal or start > offset:
            continue
        # Both scalar windows must cover the requested characters or their known
        # end. A shorter funded read is not an observation of the unread suffix.
        if any(part is not None and min(part.total, offset + maximum) > start + len(part.fragment)
               for part in (value.current, value.frozen)):
            continue
        delta = offset - start
        current = Scalar(fragment=value.current.fragment[delta:delta + maximum], total=value.current.total)
        frozen = Scalar(fragment=value.frozen.fragment[delta:delta + maximum], total=value.frozen.total) if value.frozen is not None else None
        input_count(context, hit=True)
        return NativeTextInput(current, frozen, maximum)
    return None


def native_hash(
    context: KnowledgeRequestContext, info: Root, progress: VerificationProgress, budget: Budget
) -> bool:
    if info.as_of is None:
        unavailable()
    if progress.field == 0:
        if not budget.take():
            return False
        metadata = scoped(BrainPage, context).filter(id=info.id).values_list("business_metadata", flat=True).get()
        progress.digest = digest(["native_composition.v1", str(info.id), metadata])
        progress.digest = digest([progress.digest, info.title, info.kind, info.as_of.isoformat()])
        progress.field = 1
    members = native_members(context, info.id, progress.after, budget)
    # Composition hashes use fixed TEXT_BLOCK boundaries independent of the
    # request's remaining budget. Reserve worst-case JSON escaping before a block.
    while budget.rows and budget.text_bytes >= TEXT_BLOCK * 6:
        if progress.field == 1:
            rows, expression = native_rows(context, info.id), F("body")
        else:
            item = next(members, None)
            if item is None:
                if not budget.rows:
                    return False
                progress.stage = "native_compare"
                progress.after, progress.ordinal, progress.offset = "", 0, 0
                progress.current_digest = progress.digest
                return True
            if progress.active_id is not None and progress.active_id != item.id:
                raise CatalogChanged("Library changed; refresh the read")
            if progress.active_id is None:
                progress.active_id = item.id
                progress.digest = digest(
                    [
                        progress.digest,
                        str(item.id),
                        item.source_ref,
                        item.observed_at.isoformat(),
                        item.confidence,
                    ]
                )
            rows = scoped(BrainClaim, context).filter(
                id=item.id, page_id=info.id, status="accepted"
            )
            expression = F("text")
        while budget.rows and budget.text_bytes >= TEXT_BLOCK * 6:
            fragment = native_scalar(context, info, progress, rows, expression, budget)
            if fragment is None:
                return False
            progress.digest = digest(
                [progress.digest, "scalar_block.v1", progress.offset, fragment.fragment]
            )
            progress.offset += len(fragment.fragment)
            if progress.offset == fragment.total:
                progress.offset = 0
                if progress.field == 1:
                    progress.field = 2
                else:
                    progress.after, progress.active_id = str(progress.active_id), None
                break
        if progress.offset:
            return False
    return False


class NativeComparisonRow(TypedDict):
    fragment: str
    total: int
    frozen_fragment: str | None
    frozen_total: int | None


def compare_text(left, right, expression, progress: VerificationProgress, budget: Budget,
                 *, context: KnowledgeRequestContext | None = None,
                 page_id: uuid.UUID | None = None, ordinal: int = -1) -> bool:
    while budget.rows >= 2 and budget.text_bytes >= 8:
        maximum = min(TEXT_BLOCK, budget.text_bytes // 8)
        retained = retained_text(context, page_id, progress.latest_id, ordinal, progress.offset, maximum) if context is not None and page_id is not None and progress.latest_id is not None else None
        row: NativeComparisonRow | None
        if retained is not None:
            row = {"fragment": retained.current.fragment, "total": retained.current.total,
                   "frozen_fragment": retained.frozen.fragment if retained.frozen else None,
                   "frozen_total": retained.frozen.total if retained.frozen else None}
        else:
            if context is not None:
                input_count(context, hit=False)
            frozen = right.annotate(
                fragment=Substr(expression or F("body"), progress.offset + 1, maximum),
                total=Length(expression or F("body")),
            )
            row = (
                left.annotate(
                    fragment=Substr(
                        F("body") if expression is None else F("text"), progress.offset + 1, maximum
                    ),
                    total=Length(F("body") if expression is None else F("text")),
                    frozen_fragment=Subquery(frozen.values("fragment")[:1]),
                    frozen_total=Subquery(frozen.values("total")[:1]),
                )
                .values("fragment", "total", "frozen_fragment", "frozen_total")
                .first()
            )
        budget.take(2)
        if row is None or row["frozen_fragment"] is None:
            unavailable()
        budget.text_bytes -= len(row["fragment"].encode()) + len(row["frozen_fragment"].encode())
        if row["total"] != row["frozen_total"] or row["fragment"] != row["frozen_fragment"]:
            progress.comparison_equal = False
            progress.offset = 0
            return True
        progress.offset += len(row["fragment"])
        if progress.offset == row["total"]:
            progress.offset = 0
            return True
    return False


def native_compare(
    context: KnowledgeRequestContext, info: Root, progress: VerificationProgress, budget: Budget
) -> bool:
    if progress.latest_id is None or not bool(progress.comparison_equal):
        return True
    rows = scoped(BrainPageRevision, context).filter(id=progress.latest_id, page_id=info.id)
    if not progress.body_compared:
        if not budget.take(2):
            return False
        metadata = scoped(BrainPage, context).filter(id=info.id).values_list("business_metadata", flat=True).get()
        matching = rows.filter(title=info.title, page_type=info.kind, as_of=info.as_of)
        matching = (
            matching.filter(business_metadata__isnull=True)
            if metadata is None
            else matching.filter(business_metadata=metadata)
        )
        if not matching.exists():
            progress.comparison_equal = False
            return True
        if not compare_text(native_rows(context, info.id), rows, None, progress, budget, context=context, page_id=info.id):
            return False
        progress.body_compared = True
        if not progress.comparison_equal:
            return True
    material = native_inputs(context, info.id)
    if material is not None and progress.latest_id in material.lengths:
        length = material.lengths[progress.latest_id]
        input_count(context, hit=True)
    else:
        length = rows.annotate(n=safe_array_length(F("claims"))).values_list("n", flat=True).get()
    current = scoped(BrainClaim, context).filter(page_id=info.id, status="accepted")
    count = sum(item.status == "accepted" for item in material.live.values()) if material is not None and material.live_complete else current.count()
    if count != length:
        progress.comparison_equal = False
        return True
    while progress.ordinal < length and budget.rows >= 4:
        batch = frozen_metadata(
            context, progress.latest_id, progress.ordinal, budget.rows // 4, budget, page_id=info.id
        )
        if material is not None and material.live_complete:
            members = {item.identity(): NativeMember.model_validate(material.live[item.identity()].model_dump(include=set(NativeMember.model_fields)))
                       for item in batch if item.identity() in material.live and material.live[item.identity()].status == "accepted"}
            input_count(context, hit=True)
        else:
            members = {
                row["id"]: NativeMember.model_validate(row)
                for row in current.filter(id__in=[item.identity() for item in batch]).values(
                    *NativeMember.model_fields
                )
            }
        budget.take(len(members))
        for item in batch:
            claim = members.get(item.identity())
            if (
                claim is None
                or item.text_kind != "string"
                or (claim.source_ref, claim.observed_at, claim.confidence) != item.recorded_fields()
            ):
                progress.comparison_equal = False
                return True
            element = KeyTransform(str(progress.ordinal), F("claims"))
            if not compare_text(
                current.filter(id=claim.id),
                rows,
                KeyTextTransform("text", element),
                progress,
                budget,
                context=context, page_id=info.id, ordinal=progress.ordinal,
            ):
                return False
            if not progress.comparison_equal:
                return True
            progress.ordinal += 1
    return progress.ordinal == length


def verify_page(
    context: KnowledgeRequestContext,
    progress: VerificationProgress,
    budget: Budget,
    *,
    members: list[ClaimMeta] | None = None,
    evidence: dict[uuid.UUID, list[uuid.UUID] | None] | None = None,
    project_roles: bool = True,
    native_root: Root | None = None,
) -> VerifiedPage | None:
    proofs = operation_proofs(context)
    key = proofs.key("native", [progress.selector.model_dump(mode="json"), project_roles]) if proofs else ""
    cached = proofs.native.get(key) if proofs else None
    fresh = progress == VerificationProgress(selector=progress.selector)
    if (proofs is not None and cached is not None and fresh and not budget.expired()
            and budget.rows >= cached.rows and budget.text_bytes >= cached.text_bytes
            and budget.units >= cached.units):
        require_fresh(cached.page.recheck_after)
        budget.take(cached.rows)
        budget.text_bytes -= cached.text_bytes
        budget.units -= cached.units
        proofs.hits += 1
        return cached.page.model_copy(deep=True)
    pending = proofs.pending_page(progress) if proofs else None
    before = (budget.rows, budget.text_bytes, budget.units)
    if proofs is not None:
        proofs.misses += 1
    try:
        result = _verify_page(context, progress, budget, members=members,
                              evidence=evidence, project_roles=project_roles,
                              native_root=native_root)
    except KnowledgeNotFound:
        if proofs is not None:
            proofs.pending.pop(id(progress), None)
        raise
    if proofs is not None and pending is not None:
        pending.rows += before[0] - budget.rows
        pending.text_bytes += before[1] - budget.text_bytes
        pending.units += before[2] - budget.units
        if result is None:
            proofs.incomplete += 1
        else:
            if result.authority == "accepted_claims" and not isinstance(result.displayed_revision, wire.AcceptedClaim):
                if len(pending.members) != result.member_count:
                    raise CatalogChanged("Incomplete admitted member proof")
                proofs.members[proofs.page_key(result)] = tuple(pending.members.values())
            if result.authority == "native_brain" and not result.alias_from and pending.root is not None:
                completed = CompletedNativeProof(result.model_copy(deep=True), pending.root,
                                                 pending.rows, pending.text_bytes, pending.units)
                proofs.native[key] = completed
                # project_roles affects only canonical claims. The completed native
                # branch proved no source projection, redirect, or source-backed claim.
                if pending.root.source_projection_id is None and progress.source_id is None:
                    other = proofs.key("native", [result.selector.model_dump(mode="json"), not project_roles])
                    proofs.native[other] = completed
            proofs.pending.pop(id(progress), None)
    return result


def verified_native_root(context: KnowledgeRequestContext, page: VerifiedPage) -> Root | None:
    proofs = operation_proofs(context)
    if proofs is None or page.authority != "native_brain":
        return None
    key = proofs.key("native", [page.selector.model_dump(mode="json"), True])
    completed = proofs.native.get(key)
    if completed is None or completed.page != page:
        return None
    require_fresh(completed.page.recheck_after)
    proofs.hits += 1
    return completed.root.model_copy(deep=True)


def _verify_page(
    context: KnowledgeRequestContext,
    progress: VerificationProgress,
    budget: Budget,
    *,
    members: list[ClaimMeta] | None = None,
    evidence: dict[uuid.UUID, list[uuid.UUID] | None] | None = None,
    project_roles: bool = True,
    native_root: Root | None = None,
) -> VerifiedPage | None:
    key = progress.selector.page_key
    if key.startswith("entity:"):
        result = canonical_verify(
            context, progress, budget, members=members, evidence=evidence,
            project_roles=project_roles,
        )
        return result.model_copy(update={"alias_from": progress.alias_from}) if result else None
    if key.startswith(("playbook:", "motion_brief:")):
        return verify_document(context, progress, budget)
    if key.startswith("article:"):
        return verify_article(context, progress.selector)
    if native_root is not None and key != f"brain:{native_root.id}":
        raise KnowledgeNotFound("Page unavailable")
    info = native_root if key.startswith("brain:") and native_root is not None else root(context, progress.selector)
    proofs = operation_proofs(context)
    if proofs is not None and key.startswith("brain:"):
        proofs.pending_page(progress).root = info
    if key.startswith("brain:"):
        if progress.stage in ("members", "claims", "histories") and not native_lineage(
            context, info, progress, budget
        ):
            return None
        if info.source_projection_id or progress.source_id:
            if (
                not info.source_projection_id
                or not progress.source_id
                or progress.count != 1
                or progress.selector.revision
            ):
                unavailable()
            old = (
                scoped(AcceptedKnowledgeRevision, context)
                .filter(id=progress.source_id, projection_id=info.source_projection_id)
                .exists()
            )
            canonical = (
                identity_rows(context, indexed=True)
                .filter(projection_id=info.source_projection_id)
                .order_by()
                .values_list("_key", flat=True)
                .first()
            )
            if not old or not canonical:
                unavailable()
            progress.alias_from = key
            progress.selector = Selector(page_key=canonical)
            progress.stage, progress.after, progress.count, progress.digest = "members", "", 0, ""
            result = canonical_verify(context, progress, budget, project_roles=project_roles)
            return result.model_copy(update={"alias_from": key}) if result else None
        if progress.stage == "native_hash" and not native_hash(context, info, progress, budget):
            return None
        if progress.stage != "selected":
            if not native_compare(context, info, progress, budget):
                return None
            progress.stage, progress.ordinal = "selected", 0
        latest = (
            scoped(BrainPageRevision, context)
            .filter(id=progress.latest_id, page_id=info.id)
            .values("version")
            .first()
            if progress.latest_id
            else None
        )
        current: wire.NativeRevision | wire.NativeUnversioned = (
            wire.NativeRevision(
                page_id=info.id, revision_id=progress.latest_id, version=latest["version"]
            )
            if latest and progress.latest_id is not None and progress.comparison_equal
            else wire.NativeUnversioned(
                page_id=info.id,
                content_hash=progress.current_digest,
                reason=(
                    "current_content_not_revision_bound"
                    if latest
                    else "immutable_revision_not_recorded"
                ),
            )
        )
        selected_id, displayed = info.id, current
        if progress.selector.revision is not None:
            ref = progress.selector.revision
            if not isinstance(ref, wire.NativeRevision) or ref.page_id != info.id:
                unavailable()
            if (
                not scoped(BrainPageRevision, context)
                .filter(id=ref.revision_id, page_id=info.id, version=ref.version)
                .exists()
            ):
                unavailable()
            selected_id, displayed = ref.revision_id, ref
        from .business_pages import parse_metadata

        if not budget.take():
            return None
        model = BrainPage if selected_id == info.id else BrainPageRevision
        metadata = parse_metadata(
            scoped(model, context).filter(id=selected_id).values_list("business_metadata", flat=True).get()
        )
        sources = metadata.sources if metadata else []
        while progress.ordinal < len(sources):
            source_id = uuid.UUID(sources[progress.ordinal])
            progress.claim = progress.claim or ClaimProgress(revision_id=source_id, historical=True)
            if progress.claim.revision_id != source_id:
                raise CatalogChanged("Library changed; refresh the read")
            visible, expiry = verify_claim(context, progress.claim, budget)
            progress.recheck_after = earlier(progress.recheck_after, expiry)
            require_fresh(progress.recheck_after)
            if visible is None:
                return None
            if not visible:
                unavailable()
            progress.claim = None
            progress.ordinal += 1
        return VerifiedPage(
            selector=progress.selector,
            page_key=key,
            authority="native_brain",
            root_id=info.id,
            selected_id=selected_id,
            current_id=info.id,
            displayed_revision=displayed,
            current_revision=current,
            member_count=progress.count,
            composition_hash=progress.current_digest,
            recheck_after=progress.recheck_after,
        )

    unavailable()


def content_window_affordable(progress: DeliveryProgress, budget: Budget) -> bool:
    """True when ``budget`` covers the reads ``read_content_window`` cannot pause inside.

    An article body block, a native page's first-window metadata read and its
    body block each take a row and at least one character of text budget, and
    raise rather than pause when that is missing. A caller that has just spent
    rows verifying the page checks this first and pauses instead.
    """
    page = progress.verified
    rows = 0
    if page.authority == "authored_article":
        rows = 1
    elif page.authority == "native_brain":
        rows = int(progress.window_index == 0) + int(progress.stage == 0)
    return budget.rows >= rows and (rows == 0 or budget.text_bytes >= 6)


def read_content_window(
    context: KnowledgeRequestContext, progress: DeliveryProgress, budget: Budget
) -> WindowMaterial:
    page = progress.verified
    displayed_revision = page.displayed_revision
    if page.authority == "governed_document":
        document = read_document_window(context, progress, budget)
        return WindowMaterial(displayed_revision, document.content, [], document.complete)
    if page.authority == "authored_article":
        article = read_article_content(context, progress, budget)
        return WindowMaterial(displayed_revision, article, [], article.markdown_span.complete)
    properties = []
    if page.authority == "native_brain" and progress.window_index == 0:
        from .business_pages import parse_metadata
        model = BrainPage if page.selected_id == page.root_id else BrainPageRevision
        if not budget.take():
            raise KnowledgeServiceError("Metadata read budget exhausted; reload the page.")
        metadata = scoped(model, context).filter(id=page.selected_id).values_list("business_metadata", flat=True).get()
        validated = parse_metadata(metadata)
        if validated:
            values = validated.model_dump(mode="json")
            values["approval"] = "Approved"
            values["freshness"] = (
                "Not recorded" if validated.last_verified is None or validated.review_ttl is None
                else "Stale" if django_timezone.now().date() > date.fromisoformat(validated.last_verified) + timedelta(days=validated.review_ttl)
                else "Current"
            )
            for key, value in values.items():
                text = None if value is None or value == [] else (", ".join(value) if isinstance(value, list) else str(value))
                slot = wire.DocumentSlot(key=key.replace("_", " "), text=text,
                    text_span=wire.text_span(0, text, len(text)) if text is not None else None, citations=[])
                if not budget.admit(slot):
                    raise KnowledgeServiceError("Metadata response budget exhausted; reload the page.")
                properties.append(slot)
    accepted = claim_members(context, page.selector, progress.after, budget, maximum=budget.units)
    native = native_members(context, page.root_id, progress.after, budget)
    statements, claims = [], []
    markdown = ""
    span = wire.TextSpan(start=progress.body_length, end=progress.body_length, complete=True)
    if page.authority == "native_brain" and progress.stage == 0:
        model = BrainPage if page.selected_id == page.root_id else BrainPageRevision
        row = scalar(
            scoped(model, context).filter(id=page.selected_id), F("body"), progress.offset, budget
        )
        if row is None:
            raise ValueError("Content budget required")
        budget.units -= 1
        markdown, span = row.fragment, wire.text_span(progress.offset, row.fragment, row.total)
        progress.offset, progress.body_length = span.end, row.total
        if span.complete:
            progress.stage, progress.offset = 1, 0
    complete = False
    while (
        budget.units
        and budget.rows
        and budget.text_bytes >= 4
        and (page.authority == "accepted_claims" or progress.stage == 1)
    ):
        if page.authority == "accepted_claims":
            meta = next(accepted, None)
            if meta is None:
                complete = budget.rows > 0
                break
            identity = meta.id
            progress.verification = progress.verification or VerificationProgress(
                selector=page.selector
            )
            progress.verification.claim = progress.verification.claim or ClaimProgress(
                revision_id=identity,
                historical=isinstance(page.displayed_revision, wire.AcceptedClaim),
            )
            visible, _ = verify_claim(context, progress.verification.claim, budget, metadata=meta)
            if visible is None:
                break
            progress.verification = None
            if not visible:
                progress.after, progress.offset = str(identity), 0
                continue
            rows = scoped(AcceptedKnowledgeRevision, context).filter(id=identity)
            row = scalar(rows, statement_expression(), progress.offset, budget)
            if row is None:
                break
            item_span = wire.text_span(progress.offset, row.fragment, row.total)
            statements.append(
                wire.Statement(
                    revision=wire.AcceptedClaim(revision_id=identity),
                    text=row.fragment,
                    text_span=item_span,
                    citation=wire.Citation(
                        revision_id=identity, source_ref=meta.source_ref, observed_at=meta.as_of
                    ),
                )
            )
        elif page.selected_id != page.root_id:
            rows = scoped(BrainPageRevision, context).filter(
                id=page.selected_id, page_id=page.root_id
            )
            length = (
                rows.annotate(n=safe_array_length(F("claims"))).values_list("n", flat=True).get()
            )
            if progress.ordinal >= length:
                complete = True
                break
            item = frozen_metadata(context, page.selected_id, progress.ordinal, 1, budget)[0]
            identity = item.identity()
            frozen = KeyTransform(str(progress.ordinal), F("claims"))
            source_ref, observed_at, _ = item.recorded_fields()
            row = scalar(rows, KeyTextTransform("text", frozen), progress.offset, budget)
            if row is None:
                break
            item_span = wire.text_span(progress.offset, row.fragment, row.total)
            claims.append(
                wire.NativeClaim(
                    id=identity,
                    source_ref=source_ref,
                    observed_at=observed_at,
                    text=row.fragment,
                    text_span=item_span,
                )
            )
            if item_span.complete:
                progress.ordinal += 1
        else:
            member = next(native, None)
            if member is None:
                complete = budget.rows > 0
                break
            identity = member.id
            rows = scoped(BrainClaim, context).filter(page_id=page.root_id, status="accepted")
            row = scalar(rows.filter(id=identity), F("text"), progress.offset, budget)
            if row is None:
                break
            item_span = wire.text_span(progress.offset, row.fragment, row.total)
            claims.append(
                wire.NativeClaim(
                    id=member.id,
                    source_ref=member.source_ref,
                    observed_at=member.observed_at,
                    text=row.fragment,
                    text_span=item_span,
                )
            )
        progress.offset = item_span.end
        budget.units -= 1
        if item_span.complete:
            progress.after, progress.offset = str(identity), 0
        else:
            break
    if page.authority == "accepted_claims":
        if isinstance(displayed_revision, wire.AcceptedSet):
            displayed_revision = displayed_revision.model_copy(
                update={
                    "current_revision_ids": list(
                        dict.fromkeys(item.revision.revision_id for item in statements)
                    ),
                    "truncated": progress.window_index > 0
                    or not complete
                    or len(statements) != page.member_count,
                }
            )
        content: wire.Content = wire.AcceptedContent(statements=statements)
    else:
        reason = None
        if isinstance(displayed_revision, wire.NativeRevision) and (
            complete or progress.stage == 2
        ):
            if progress.stage != 2:
                progress.stage, progress.offset = 2, 0
            rows = scoped(BrainPageRevision, context).filter(
                id=displayed_revision.revision_id,
                page_id=page.root_id,
                version=displayed_revision.version,
            )
            value = scalar(rows, F("reason"), progress.offset, budget) if budget.units else None
            complete = value is not None and progress.offset + len(value.fragment) == value.total
            if value is not None:
                budget.units -= 1
                reason_span = wire.text_span(progress.offset, value.fragment, value.total)
                progress.offset = reason_span.end
                if value.total:
                    reason = wire.RecordedReasonFragment(text=value.fragment, text_span=reason_span)
        content = wire.NativeContent(
            markdown=markdown, markdown_span=span, claims=claims, revision_reason=reason
        )
    return WindowMaterial(displayed_revision, content, properties, complete)


@dataclass(frozen=True)
class ObservedNativeBody:
    start: int
    fragment: str
    total: int


def _covered_native_body(observed: tuple[ObservedNativeBody, ...], offset: int, maximum: int) -> tuple[str, int] | None:
    if offset < 0:
        raise ValueError('Negative scalar offset')
    if not observed or maximum < 1:
        return None
    totals = {part.total for part in observed}
    if len(totals) != 1:
        return None
    total = next(iter(totals))
    if total < 0 or any(part.start < 0 or part.start + len(part.fragment) > total for part in observed):
        return None
    # Beyond EOF requires actual observation of EOF, never a guessed suffix.
    if offset >= total:
        return ('', total) if any(part.start + len(part.fragment) == total for part in observed) else None
    end = min(total, offset + maximum)
    position = offset
    fragments = []
    while position < end:
        candidates = [part for part in observed if part.start <= position < part.start + len(part.fragment)]
        if not candidates:
            return None
        selected = max(candidates, key=lambda part: part.start + len(part.fragment))
        stop = min(end, selected.start + len(selected.fragment))
        value = selected.fragment[position - selected.start:stop - selected.start]
        for part in observed:
            shared_start = max(position, part.start)
            shared_end = min(stop, part.start + len(part.fragment))
            if shared_start < shared_end and part.fragment[shared_start - part.start:shared_end - part.start] != value[shared_start-position:shared_end-position]:
                return None
        fragments.append(value)
        position = stop
    return ''.join(fragments), total


def observed_native_body(context: KnowledgeRequestContext, identity: uuid.UUID, offset: int, budget: Budget, *, frozen_model: bool = False) -> tuple[bool, Scalar | None]:
    if offset < 0:
        raise ValueError('Negative scalar offset')
    maximum = min(TEXT_BLOCK, budget.text_bytes // 6)
    if maximum < 1 or budget.rows < 1:
        return True, None
    proofs = operation_proofs(context)
    if proofs is None:
        return False, None
    matched: tuple[CompletedNativeProof, bool] | None = None
    binding: str | None = None
    for completed in proofs.native.values():
        page = completed.page
        if page.authority != 'native_brain' or page.alias_from or page.root_id != completed.root.id:
            continue
        current = identity == page.root_id
        frozen = (isinstance(page.current_revision, wire.NativeRevision)
                  and identity == page.current_revision.revision_id
                  and page.selected_id == identity
                  and page.displayed_revision == page.current_revision)
        if (current and not frozen_model) or (frozen and frozen_model):
            candidate_binding = digest([str(page.root_id), page.current_revision.model_dump(mode='json')])
            if binding is not None and binding != candidate_binding:
                return False, None
            binding = candidate_binding
            matched = (completed, current and not frozen_model)
    if matched is None:
        return False, None
    completed, current = matched
    require_fresh(completed.page.recheck_after)
    material = proofs.native_inputs.get(proofs.key('native_inputs.v1', str(completed.page.root_id)))
    if material is None:
        return False, None
    revisions = {rev for rev, ordinal, _ in material.text if ordinal == -1}
    if len(revisions) != 1:
        return False, None
    revision = next(iter(revisions))
    if not current and revision != identity:
        return False, None
    observed: list[ObservedNativeBody] = []
    for (rev, ordinal, start), value in material.text.items():
        if rev != revision or ordinal != -1:
            continue
        part = value.current if current else value.frozen
        if part is None:
            return False, None
        observed.append(ObservedNativeBody(start, part.fragment, part.total))
    covered = _covered_native_body(tuple(observed), offset, maximum)
    if covered is None:
        return False, None
    budget.take()
    input_count(context, hit=True)
    result = Scalar(fragment=covered[0], total=covered[1])
    budget.text_bytes -= len(JSONRenderer().render(result.fragment)) - 2
    return True, result
