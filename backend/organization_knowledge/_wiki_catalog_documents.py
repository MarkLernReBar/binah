"""Source-root metadata and bounded authored/governed document reads."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, ClassVar, Literal, NoReturn

from django.db import DataError, transaction
from django.db.models import Case, CharField, F, Func, JSONField, OuterRef, Q, Subquery, Value, When
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast, JSONObject, Length, Substr
from django.db.models.lookups import Exact

from tenancy.connection_manager import current_tenant_db_alias

from . import wiki_catalog_contracts as wire
from ._wiki_catalog_sources import (
    Budget,
    CatalogChanged,
    ClaimProgress,
    DeliveryProgress,
    Selector,
    VerificationProgress,
    VerifiedPage,
    article_rows,
    claim_metadata,
    digest,
    earlier,
    identity_rows,
    json_kind,
    safe_array_length,
    scalar,
    scoped,
    verify_claim,
)
from .models import (
    AcceptedKnowledgeRevision,
    BrainPage,
    Brief,
    KnowledgeRevision,
    Playbook,
    PlaybookSlot,
    PlaybookSourceBinding,
)
from .services import KnowledgeNotFound, KnowledgeRequestContext


class DocumentMeta(wire.Closed):
    id: uuid.UUID
    title: str
    slug: str
    kind: str
    created_at: datetime
    updated_at: datetime | None = None
    as_of: datetime | None = None
    revision: int
    folder: str = ""
    playbook_id: uuid.UUID | None = None
    roles: list[dict[str, Any]] | None = None
    omit_when_none: ClassVar[tuple[str, ...]] = ("roles",)


class Binding(wire.Closed):
    id: uuid.UUID
    slot_key: str
    source_ref: str
    selector: str
    freshness_min: datetime | None
    slot_type: str


@dataclass(frozen=True)
class BindingResult:
    available: bool
    revision_id: uuid.UUID | None


@dataclass(frozen=True)
class DocumentWindow:
    content: wire.DocumentContent
    complete: bool


def document_rows(context: KnowledgeRequestContext, brief: bool = False):
    model, identity = (Brief, "brief_ref") if brief else (Playbook, "slug")
    newest = (
        scoped(model, context)
        .filter(**{identity: OuterRef(identity)})
        .order_by("-revision")
        .values("id")[:1]
    )
    rows = scoped(model, context).filter(id=Subquery(newest))
    if not brief:
        return rows.filter(status="active")
    return (
        rows.filter(
            playbook__organization_id=context.organization_id,
            playbook_revision_ref=F("playbook__revision"),
            playbook__slug__in=document_rows(context).values("slug"),
        )
        .annotate(approval_count=safe_array_length(F("approvals")))
        .filter(approval_count__gt=0)
    )


def document_root(
    context: KnowledgeRequestContext, selector: Selector, *, selected: bool = False
) -> DocumentMeta:
    key = selector.page_key
    brief = key.startswith("motion_brief:")
    if not brief and not key.startswith("playbook:"):
        raise KnowledgeNotFound("Page unavailable")
    model = Brief if brief else Playbook
    identity: dict[str, uuid.UUID | str] = (
        {"brief_ref": uuid.UUID(key[13:])} if brief else {"slug": key[9:]}
    )
    rows = document_rows(context, brief).filter(**identity)
    if selected and selector.revision:
        ref = selector.revision
        if (
            not isinstance(ref, wire.DocumentRevision)
            or ref.subject_key != key
            or ref.document_kind != ("motion_brief" if brief else "playbook")
        ):
            raise KnowledgeNotFound("Page unavailable")
        rows = scoped(model, context).filter(**identity, revision=ref.revision)
        if brief:
            rows = (
                rows.filter(
                    playbook__organization_id=context.organization_id,
                    playbook_revision_ref=F("playbook__revision"),
                    playbook__slug__in=document_rows(context).values("slug"),
                )
                .annotate(n=safe_array_length(F("approvals")))
                .filter(n__gt=0)
            )
        else:
            rows = rows.filter(status="active")
    fields = ["id", "title", "slug", "kind", "created_at", "revision"]
    if brief:
        rows = rows.annotate(
            title=F("playbook__title"),
            slug=F("playbook__slug"),
            kind=Value("brief"),
        )
        fields.append("playbook_id")
    else:
        rows = rows.annotate(kind=Value("play"))
    row = rows.values(*fields).first()
    if row is None:
        raise KnowledgeNotFound("Page unavailable")
    if brief:
        row["title"] = f"Motion brief — {row['title']}"[:255]
    return DocumentMeta.model_validate(row)


def bindings(context: KnowledgeRequestContext, playbook_id: uuid.UUID):
    slot_type = (
        scoped(PlaybookSlot, context)
        .filter(playbook_id=playbook_id, key=OuterRef("slot_key"))
        .values("slot_type")[:1]
    )
    return (
        scoped(PlaybookSourceBinding, context)
        .filter(playbook_id=playbook_id, playbook__organization_id=context.organization_id)
        .annotate(slot_type=Subquery(slot_type))
    )


def selected_values(context: KnowledgeRequestContext, binding: Binding):
    if binding.source_ref.startswith("entity:"):
        from ._wiki_catalog_sources import operation_proofs, require_fresh

        proofs = operation_proofs(context)
        key = proofs.key("current_page_members.v1", binding.source_ref) if proofs else ""
        material = proofs.page_reads.get(key) if proofs else None
        if proofs is not None and material is not None:
            if material.binding != key:
                raise CatalogChanged("Source member binding changed")
            for member in material.members:
                require_fresh(earlier(member.current_deadline, member.retention_until))
            # This set came from the full current predicate, not the structural
            # candidate window. Payload projection grants no verification authority.
            rows = scoped(AcceptedKnowledgeRevision, context).filter(
                id__in=[member.id for member in material.members]
            )
            proofs.governed_input_hits += 1
        else:
            rows = identity_rows(context, indexed=True).filter(_key=binding.source_ref)
    else:
        try:
            rows = identity_rows(context).filter(id=uuid.UUID(binding.source_ref))
        except ValueError:
            # A source_ref that is neither an entity key nor a UUID names no source, so the
            # binding is not verifiable. The rows still carry the selector annotations below:
            # every caller reads selected_value/selected_kind/selected_text, and an
            # unannotated queryset raises FieldError instead of answering "not verifiable".
            rows = identity_rows(context).none()
    expression, valid = F("payload"), Q()
    for ordinal, part in enumerate(binding.selector.split(".")):
        alias = f"selector_parent_{ordinal}"
        rows = rows.annotate(**{alias: json_kind(expression)})
        valid &= Q(**{alias: "object"})
        text = KeyTextTransform(part, expression)
        expression = KeyTransform(part, expression)
    return rows.annotate(
        selected_value=expression,
        selected_kind=Case(When(valid, then=json_kind(expression)), default=Value("invalid_path")),
        selected_text=text,
    )


def verify_binding(
    context: KnowledgeRequestContext,
    binding: Binding,
    progress: VerificationProgress,
    budget: Budget,
) -> BindingResult | None:
    if (
        scoped(PlaybookSourceBinding, context)
        .filter(
            playbook_id__in=scoped(PlaybookSourceBinding, context)
            .filter(id=binding.id)
            .values("playbook_id"),
            slot_key=binding.slot_key,
        )
        .exclude(id=binding.id)
        .exists()
    ):
        return BindingResult(False, None)
    candidates = selected_values(context, binding)
    if binding.freshness_min:
        candidates = candidates.filter(as_of__gte=binding.freshness_min)
    while budget.rows and budget.text_bytes >= 256:
        if progress.claim is None:
            rows = candidates
            if progress.nested_after:
                rows = rows.filter(id__gt=progress.nested_after)
            item = (
                rows.annotate(
                    stripped=Func(
                        F("selected_text"),
                        Value("".join(chr(n) for n in range(0x3100) if chr(n).isspace())),
                        function="btrim",
                        output_field=CharField(),
                    ),
                )
                .annotate(scalar_length=Length("stripped"), date_text=Substr("stripped", 1, 64))
                .order_by("id")
                .annotate(blank=Case(When(stripped="", then=Value(True)), default=Value(False)))
                .values("id", "selected_kind", "scalar_length", "date_text", "blank")
                .first()
            )
            if item is None:
                break
            budget.text_bytes -= len((item["date_text"] or "").encode("utf-8"))
            if item["selected_kind"] not in (
                {"array"} if binding.slot_type == "list" else {"string", "number"}
            ):
                progress.comparison_equal = False
            if item["blank"]:
                progress.comparison_equal = False
            if binding.slot_type == "date":
                try:
                    date.fromisoformat(item["date_text"].strip())
                    progress.comparison_equal &= item["scalar_length"] <= 64
                except (AttributeError, TypeError, ValueError):
                    progress.comparison_equal = False
            progress.claim = ClaimProgress(revision_id=item["id"])
        visible, expiry = verify_claim(context, progress.claim, budget)
        progress.recheck_after = earlier(progress.recheck_after, expiry)
        if visible is None:
            return None
        identity = progress.claim.revision_id
        if visible:
            first = (
                candidates.filter(id=progress.source_id).values("selected_value")[:1]
                if progress.source_id
                else None
            )
            if (
                first is not None
                and not candidates.filter(id=identity, selected_value=Subquery(first)).exists()
            ):
                progress.comparison_equal = False
            progress.source_id = progress.source_id or identity
        progress.nested_after, progress.claim = str(identity), None
    else:
        return None
    available = progress.source_id is not None and progress.comparison_equal
    if available:
        rows = candidates.filter(id=progress.source_id)
        if binding.slot_type == "list":
            available = (
                rows.annotate(n=safe_array_length(F("selected_value"))).filter(n__gt=0).exists()
            )
        else:
            available = rows.exclude(selected_text__isnull=True).exists()
    return BindingResult(available, progress.source_id if available else None)


def verify_document(
    context: KnowledgeRequestContext, progress: VerificationProgress, budget: Budget
) -> VerifiedPage | None:
    current = document_root(context, progress.selector)
    selected = document_root(context, progress.selector, selected=True)
    playbook_id = selected.playbook_id or selected.id
    rows = bindings(context, playbook_id)
    progress.digest = progress.digest or digest([str(current.id), str(selected.id)])
    while budget.rows:
        if progress.active_id is None:
            choices = rows.filter(id__gt=progress.after) if progress.after else rows
            item = choices.order_by("id").values(*Binding.model_fields).first()
            if item is None:
                break
            budget.take()
            if item["slot_type"] is None:
                raise KnowledgeNotFound("Page unavailable")
            progress.active_id = item["id"]
        item = Binding.model_validate(
            rows.filter(id=progress.active_id).values(*Binding.model_fields).get()
        )
        result = verify_binding(context, item, progress, budget)
        if result is None:
            return None
        progress.digest = digest(
            [progress.digest, str(item.id), result.available, str(result.revision_id)]
        )
        progress.after, progress.active_id, progress.source_id = str(item.id), None, None
        progress.nested_after, progress.comparison_equal = "", True
    else:
        return None
    kind: Literal["motion_brief", "playbook"] = (
        "motion_brief" if selected.playbook_id else "playbook"
    )
    return VerifiedPage(
        selector=progress.selector,
        page_key=progress.selector.page_key,
        authority="governed_document",
        root_id=current.id,
        selected_id=selected.id,
        current_id=current.id,
        current_revision=wire.DocumentRevision(
            subject_key=progress.selector.page_key, document_kind=kind, revision=current.revision
        ),
        displayed_revision=wire.DocumentRevision(
            subject_key=progress.selector.page_key, document_kind=kind, revision=selected.revision
        ),
        composition_hash=progress.digest,
        recheck_after=progress.recheck_after,
    )


def component(
    context: KnowledgeRequestContext,
    rows,
    expression,
    *,
    field: wire.DocumentField,
    key: str,
    progress: DeliveryProgress,
    budget: Budget,
    representation: str = "text",
    citation: wire.Citation | None = None,
) -> wire.DocumentComponent | None:
    value = scalar(rows, expression, progress.offset, budget)
    if value is None:
        return None
    end = progress.offset + len(value.fragment)
    result = wire.DocumentComponent.model_validate(
        {
            "field": field,
            "key": key,
            "text": value.fragment,
            "text_span": {"start": progress.offset, "end": end, "complete": end == value.total},
            "representation": representation,
            "availability": "available",
            "citations": [citation] if citation else [],
        }
    )
    progress.offset = end
    budget.units -= 1
    if result.text_span.complete:
        progress.offset = 0
    return result


def brief_value_available(context, rows, slot_rows, key, slot_type, required, binding, result):
    value = KeyTransform(key, F("bindings_resolved"))
    if binding is not None:
        selected = selected_values(context, binding).filter(id=result.revision_id)
        expected = (
            F("selected_value")
            if slot_type == "list"
            else Func(F("selected_text"), function="to_jsonb", output_field=JSONField())
        )
        return rows.filter(
            Exact(value, Subquery(selected.annotate(expected=expected).values("expected")[:1]))
        ).exists()
    has_default = slot_rows.filter(default_rule__isnull=False).exclude(default_rule="").exists()
    if not has_default:
        return (
            not required
            and rows.filter(Exact(value, Value(None, output_field=JSONField()))).exists()
        )
    if slot_type == "date":
        item = (
            slot_rows.annotate(
                trimmed=Func(
                    F("default_rule"),
                    Value("".join(chr(n) for n in range(0x3100) if chr(n).isspace())),
                    function="btrim",
                    output_field=CharField(),
                )
            )
            .annotate(text=Substr("trimmed", 1, 64), size=Length("trimmed"))
            .values("text", "size")
            .get()
        )
        try:
            date.fromisoformat(item["text"].strip())
        except (AttributeError, ValueError):
            return False
        if item["size"] > 64:
            return False
    expected = (
        Cast("default_rule", JSONField())
        if slot_type == "list"
        else Func(F("default_rule"), function="to_jsonb", output_field=JSONField())
    )
    try:
        with transaction.atomic(using=current_tenant_db_alias()):
            defaults = slot_rows.annotate(expected=expected)
            if slot_type == "list":
                defaults = defaults.annotate(length=safe_array_length(F("expected"))).filter(
                    length__gt=0
                )
            return rows.filter(Exact(value, Subquery(defaults.values("expected")[:1]))).exists()
    except DataError:
        # An invalid operator-authored JSON default is an explicit unavailable value.
        return False


def read_document_window(
    context: KnowledgeRequestContext, progress: DeliveryProgress, budget: Budget
) -> DocumentWindow:
    page = progress.verified
    brief = (
        isinstance(page.displayed_revision, wire.DocumentRevision)
        and page.displayed_revision.document_kind == "motion_brief"
    )
    model = Brief if brief else Playbook
    root_rows = scoped(model, context).filter(id=page.selected_id)
    playbook_id = (
        root_rows.values_list("playbook_id", flat=True).get() if brief else page.selected_id
    )
    components: list[wire.DocumentComponent] = []
    fields: tuple[wire.DocumentField, ...]
    if brief:
        fields = (
            "identity",
            "creator",
            "pinned_playbook",
            "resolved_binding",
            "adjustment",
            "approval",
            "freshness",
        )
    else:
        fields = (
            "identity",
            "motion_type",
            "status",
            "slot_description",
            "slot_default",
            "slot_type",
            "slot_required",
            "source_binding",
            "chain_stage",
            "exemplar",
            "used_by",
            "freshness",
        )
    while (
        progress.stage < len(fields) and budget.units and budget.rows and budget.text_bytes >= 256
    ):
        if not budget.take(4):
            break
        field = fields[progress.stage]
        key: str = field
        rows, representation, citation = root_rows, "text", None
        if field == "identity":
            expression = Cast(
                JSONObject(
                    revision=F("revision"),
                    **(
                        {"brief_ref": Cast("brief_ref", CharField())}
                        if brief
                        else {"slug": F("slug"), "title": F("title")}
                    ),
                ),
                CharField(),
            )
            representation = "json"
        elif field in ("motion_type", "status"):
            expression = F(field)
        elif field == "creator":
            expression = Cast(JSONObject(created_by=F("created_by_id")), CharField())
            representation = "json"
        elif field == "pinned_playbook":
            expression = Cast(
                JSONObject(
                    subject_key=F("playbook__slug"),
                    title=F("playbook__title"),
                    revision=F("playbook_revision_ref"),
                ),
                CharField(),
            )
            representation = "json"
        elif field.startswith("slot_") or field in (
            "resolved_binding",
            "source_binding",
            "freshness",
        ):
            slots = scoped(PlaybookSlot, context).filter(
                playbook_id=playbook_id, playbook__organization_id=context.organization_id
            )
            if progress.after:
                slots = slots.filter(key__gt=progress.after)
            slot = slots.order_by("key").values("id", "key", "slot_type", "required").first()
            if slot is None:
                progress.stage, progress.after = progress.stage + 1, ""
                continue
            key = slot["key"]
            binding_row = (
                bindings(context, playbook_id)
                .filter(slot_key=key)
                .values(*Binding.model_fields)
                .first()
            )
            result = BindingResult(True, None)
            if binding_row and field in ("source_binding", "freshness", "resolved_binding"):
                binding = Binding.model_validate(binding_row)
                progress.verification = progress.verification or VerificationProgress(
                    selector=page.selector
                )
                verified_binding = verify_binding(context, binding, progress.verification, budget)
                if verified_binding is None:
                    break
                result = verified_binding
                if result.available and result.revision_id is not None:
                    meta = claim_metadata(context, result.revision_id)
                    if meta is None:
                        raise KnowledgeNotFound("Page unavailable")
                    citation = wire.Citation(
                        revision_id=meta.id, source_ref=meta.source_ref, observed_at=meta.as_of
                    )
            if not result.available:
                components.append(
                    wire.DocumentComponent(
                        field=field,
                        key=key,
                        representation="text",
                        availability="unavailable",
                        text="",
                        text_span=wire.TextSpan(start=0, end=0, complete=True),
                        citations=[],
                    )
                )
                budget.units -= 1
                progress.after, progress.verification = key, None
                continue
            rows = scoped(PlaybookSlot, context).filter(id=slot["id"])
            if field in ("source_binding", "freshness"):
                if not binding_row:
                    progress.after = key
                    continue
                rows = bindings(context, playbook_id).filter(id=binding.id)
                expression = Cast(
                    JSONObject(
                        source_ref=F("source_ref"),
                        selector=F("selector"),
                        freshness_min=F("freshness_min"),
                    ),
                    CharField(),
                )
                representation = "json"
            elif field == "resolved_binding":
                rows = root_rows
                expression = Cast(KeyTransform(key, F("bindings_resolved")), CharField())
                representation = "json"
                if not brief_value_available(
                    context,
                    rows,
                    scoped(PlaybookSlot, context).filter(id=slot["id"]),
                    key,
                    slot["slot_type"],
                    slot["required"],
                    binding if binding_row else None,
                    result,
                ):
                    components.append(
                        wire.DocumentComponent(
                            field=field,
                            key=key,
                            representation="json",
                            availability="unavailable",
                            text="",
                            text_span=wire.TextSpan(start=0, end=0, complete=True),
                            citations=[],
                        )
                    )
                    progress.after, progress.verification = key, None
                    continue
            elif field == "slot_description":
                expression = F("human_description")
            elif field == "slot_default":
                expression = Cast(JSONObject(default_rule=F("default_rule")), CharField())
                representation = "json"
            elif field == "slot_required":
                expression, representation = Cast(F("required"), CharField()), "json"
            else:
                expression = F("slot_type")
        elif field == "used_by":
            rows = document_rows(context, True).filter(playbook_id=playbook_id)
            if progress.after:
                rows = rows.filter(id__gt=progress.after)
            identity = rows.order_by("id").values_list("id", flat=True).first()
            if identity is None:
                progress.stage, progress.after = progress.stage + 1, ""
                continue
            key, rows, representation = str(identity), rows.filter(id=identity), "json"
            expression = Cast(
                JSONObject(brief_ref=Cast("brief_ref", CharField()), revision=F("revision")),
                CharField(),
            )
        else:
            column = {
                "chain_stage": "chain",
                "exemplar": "exemplars",
                "adjustment": "adjustments",
                "approval": "approvals",
            }[field]
            length = (
                root_rows.annotate(n=safe_array_length(F(column))).values_list("n", flat=True).get()
            )
            if length is None:
                raise KnowledgeNotFound("Page unavailable")
            if progress.ordinal >= length:
                progress.stage, progress.ordinal = progress.stage + 1, 0
                continue
            key, representation = str(progress.ordinal), "json"
            expression = Cast(KeyTransform(key, F(column)), CharField())
        item = component(
            context,
            rows,
            expression,
            field=field,
            key=key,
            progress=progress,
            budget=budget,
            representation=representation,
            citation=citation,
        )
        if item is None:
            break
        components.append(item)
        if not item.text_span.complete:
            break
        if field.startswith("slot_") or field in (
            "resolved_binding",
            "source_binding",
            "freshness",
            "used_by",
        ):
            progress.after, progress.verification = key, None
        elif field in ("chain_stage", "exemplar", "adjustment", "approval"):
            progress.ordinal += 1
        else:
            progress.stage += 1
    return DocumentWindow(
        wire.DocumentContent(
            document_kind="motion_brief" if brief else "playbook", slots=[], components=components
        ),
        progress.stage == len(fields),
    )


def article_root(context: KnowledgeRequestContext, selector: Selector) -> DocumentMeta:
    key = selector.page_key
    row = (
        article_rows(context, source_ref=key[8:])
        .filter(knowledge_object__source_ref=key[8:])
        .annotate(
            title=Substr(KeyTextTransform("title", "payload"), 1, 200),
            slug=F("knowledge_object__source_ref"),
            kind=Value("authored_article"),
            as_of=F("observed_at"),
            revision=F("revision_number"),
        )
        .values("id", "title", "slug", "kind", "created_at", "as_of", "revision")
        .first()
    )
    if row is None:
        raise KnowledgeNotFound("Page unavailable")
    return DocumentMeta.model_validate(row)


def verify_article(context: KnowledgeRequestContext, selector: Selector) -> VerifiedPage:
    key = selector.page_key
    info = article_root(context, selector)
    current = wire.ArticleRevision(subject_key=key, revision_number=info.revision)
    selected_id, displayed = info.id, current
    if selector.revision is not None:
        ref = selector.revision
        if not isinstance(ref, wire.ArticleRevision) or ref.subject_key != key:
            raise KnowledgeNotFound("Page unavailable")
        selected_id = (
            scoped(KnowledgeRevision, context)
            .filter(
                knowledge_object_id=Subquery(
                    article_rows(context).filter(id=info.id).values("knowledge_object_id")[:1]
                ),
                revision_number=ref.revision_number,
            )
            .values_list("id", flat=True)
            .first()
        )
        if not selected_id:
            raise KnowledgeNotFound("Page unavailable")
        displayed = ref
    expiry = (
        article_rows(context)
        .filter(id=info.id)
        .values_list("knowledge_object__retention_until", flat=True)
        .get()
    )
    return VerifiedPage(
        selector=selector,
        page_key=key,
        authority="authored_article",
        root_id=info.id,
        current_id=info.id,
        selected_id=selected_id,
        current_revision=current,
        displayed_revision=displayed,
        composition_hash=digest([key, str(selected_id)]),
        recheck_after=expiry,
    )


def read_article_content(
    context: KnowledgeRequestContext, progress: DeliveryProgress, budget: Budget
) -> wire.ArticleContent:
    value = scalar(
        scoped(KnowledgeRevision, context).filter(id=progress.verified.selected_id),
        KeyTextTransform("body", "payload"),
        progress.offset,
        budget,
    )
    if value is None:
        raise ValueError("Content budget required")
    span = wire.TextSpan(
        start=progress.offset,
        end=progress.offset + len(value.fragment),
        complete=progress.offset + len(value.fragment) == value.total,
    )
    progress.offset = span.end
    return wire.ArticleContent(markdown=value.fragment, markdown_span=span)


class Root(DocumentMeta):
    revision: int = 0
    source_projection_id: uuid.UUID | None = None


def native_library(context: KnowledgeRequestContext):
    """Every native page this reader can open, and the only predicate that says so.

    A native page is knowledge in its own right: it is not an accepted projection, so it
    is admitted by the Brain tables. ``index`` and ``outcome`` pages are navigational and
    diagnostic rather than readable pages, and a proposed page is not knowledge yet, so
    neither is addressable here -- which is what makes a mention of one not a link.

    One predicate, two readers: ``native_rows`` addresses a page by id, and a read that
    has to decide whether several named pages are openable (a page's neighbors) asks this
    same query. A second copy of the rule would let the two answers drift.
    """

    return (
        scoped(BrainPage, context)
        .filter(status="accepted")
        .exclude(page_type__in=("index", "outcome"))
    )


def native_rows(context: KnowledgeRequestContext, page_id: uuid.UUID):
    return native_library(context).filter(id=page_id)


def root(context: KnowledgeRequestContext, selector: Selector) -> Root:
    key = selector.page_key
    if key.startswith("article:"):
        return Root.model_validate(article_root(context, selector).model_dump())
    if key.startswith("brain:"):
        try:
            page_id = uuid.UUID(key[6:])
        except ValueError as exc:
            raise KnowledgeNotFound("Page unavailable") from exc
        row = (
            native_rows(context, page_id)
            .annotate(kind=F("page_type"))
            .values(
                "id",
                "title",
                "slug",
                "kind",
                "created_at",
                "updated_at",
                "as_of",
                "folder",
                "source_projection_id",
                "roles",
            )
            .first()
        )
    else:
        return Root.model_validate(document_root(context, selector).model_dump())
    if row is None:
        raise KnowledgeNotFound("Page unavailable")
    return Root.model_validate(row)


def unavailable() -> NoReturn:
    raise KnowledgeNotFound("Page unavailable")
