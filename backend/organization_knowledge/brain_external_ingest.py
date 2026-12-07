"""View-driven external signal and chunked-document intake into the Company Brain.

Consumes normalized payloads from Slack threads, Fathom/Gong call transcripts,
HubSpot/Salesforce deal outcomes or reply objections, Trainer writing preferences,
and multi-section documents without importing ``integrations`` or ``ai_learning``
and without calling any direct activation routine. Every write queues a ``proposed``
``BrainPage`` / ``BrainClaim`` through :mod:`organization_knowledge.brain_review`.
"""

from __future__ import annotations

from datetime import datetime
import logging
import re
from typing import Any, Literal, Mapping
import uuid

from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify
from pydantic import BaseModel, ConfigDict, Field, field_validator
from tenancy.connection_manager import current_tenant_db_alias

from . import brain_ingest, brain_review, brain_suggest, brain_supersede
from .business_pages import DecisionContextSpec
from .models import BrainClaim, BrainPage
from .services import (
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _validate_context,
)

logger = logging.getLogger(__name__)

SignalKind = Literal[
    "slack_thread",
    "call_transcript",
    "crm_outcome",
    "trainer_signal",
    "chunked_document",
]

_DEFAULT_PAGE_TYPE_BY_SIGNAL: dict[str, tuple[str, str]] = {
    "slack_thread": ("decision", "company"),
    "call_transcript": ("decision", "customers-and-icp"),
    "crm_outcome": ("objection", "objections-and-competitors"),
    "trainer_signal": ("sequence-pattern", "messaging-and-voice"),
    "chunked_document": ("company-description", "company"),
}

_SUBKIND_PAGE_TYPE: dict[str, tuple[str, str]] = {
    "decision_rationale": ("decision", "company"),
    "objection_raised": ("objection", "objections-and-competitors"),
    "competitor_mention": ("competitor", "objections-and-competitors"),
    "customer_proof": ("customer-proof", "customers-and-icp"),
    "closed_won": ("customer-proof", "customers-and-icp"),
    "closed_lost": ("objection", "objections-and-competitors"),
    "reply_objection": ("objection", "objections-and-competitors"),
    "voice_rule": ("voice-and-rules", "messaging-and-voice"),
    "sequence_pattern": ("sequence-pattern", "playbooks"),
}

_FOLDER_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,99}$")


class ExternalSignalInput(BaseModel):
    """Normalized external signal payload pushed into the Company Brain."""

    model_config = ConfigDict(extra="forbid", strict=True)

    signal_kind: SignalKind
    source_ref: str = Field(min_length=1, max_length=512)
    title: str = Field(min_length=1, max_length=255)
    statement: str = Field(min_length=1, max_length=8000)
    body: str = Field(default="", max_length=400000)
    subkind: str = Field(default="", max_length=60)
    page_type: str = Field(default="", max_length=60)
    folder: str = Field(default="", max_length=100)
    category: str = Field(default="", max_length=100)
    review_ttl: int | None = Field(default=None, ge=1, le=3650)
    visibility: Literal["org", "team", "role"] = "org"
    visibility_team_key: str = Field(default="", max_length=100)
    visibility_roles: list[str] | None = None
    supersedes_claim_id: str | None = None
    decision_context: DecisionContextSpec | None = None

    @field_validator("source_ref", "title", "statement")
    @classmethod
    def require_trimmed(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("field must not be blank")
        return text


_SLUG_ILLEGAL = re.compile(r"[^a-z0-9-]+")


def _slug_base(title: str, fallback: str = "signal") -> str:
    """A slug this product accepts, from any title a source can carry.

    ``slugify`` keeps underscores (a ``\\w`` character), while ``BrainPage.clean``
    accepts only lowercase letters, digits and hyphens. A perfectly ordinary title
    such as ``#251 20160601_test`` therefore produced a slug the page could never
    be saved with, and the whole item failed at the review door. The illegal
    characters are dropped here — the TITLE keeps them, so a reviewer still sees
    the source's own wording.
    """

    slug = _SLUG_ILLEGAL.sub("-", slugify(title).lower()).strip("-")[:150].strip("-")
    return slug or fallback


def _existing_claim_for_source_ref(organization_id: Any, source_ref: str, *, using: str) -> BrainClaim | None:
    return (
        BrainClaim.objects.for_organization(organization_id)
        .using(using)
        .select_related("page")
        .filter(source_ref=source_ref)
        .exclude(review_decisions__outcome="dismissed")
        .order_by("-observed_at", "-id")
        .first()
    )


def _allocate_slug_and_propose(
    context: KnowledgeRequestContext,
    *,
    page_type: str,
    title: str,
    base_slug: str,
    body: str,
    as_of: datetime,
    folder: str,
    category: str,
    claims: list[dict[str, Any]],
    catalog_proposal: Mapping[str, Any],
) -> dict[str, Any]:
    for suffix in range(1, 50):
        candidate_slug = base_slug if suffix == 1 else f"{base_slug}-{suffix}"
        try:
            return brain_review.propose_page(
                context,
                page_type=page_type,
                title=title,
                slug=candidate_slug,
                body=body,
                as_of=as_of,
                author_kind=BrainPage.AuthorKind.MEMBER,
                author_ref=context.actor_id,
                folder=folder,
                claims=claims,
                category=category,
                catalog_proposal=catalog_proposal,
            )
        except brain_review.BrainReviewConflict:
            continue
    raise KnowledgeServiceError("could not find a free page slug")


def ingest_external_signal(
    context: KnowledgeRequestContext,
    payload: Mapping[str, Any],
    *,
    observed_at: datetime | None = None,
) -> dict[str, Any]:
    """Validate and ingest one normalized external signal or chunked document into the Brain review queue."""
    _validate_context(context, write=True)
    try:
        signal = ExternalSignalInput.model_validate(dict(payload))
    except Exception as exc:
        raise KnowledgeServiceError(f"Invalid external signal payload: {exc}") from exc

    as_of = observed_at if observed_at is not None else timezone.now()
    default_type, default_folder = _SUBKIND_PAGE_TYPE.get(
        signal.subkind.strip().lower(),
        _DEFAULT_PAGE_TYPE_BY_SIGNAL[signal.signal_kind],
    )
    resolved_page_type = signal.page_type.strip() or default_type
    category = signal.category or default_folder
    if category not in brain_suggest.CATEGORY_VALUES:
        raise KnowledgeServiceError("unknown knowledge category")
    resolved_folder = signal.folder.strip() or default_folder
    if not _FOLDER_RE.fullmatch(resolved_folder):
        raise KnowledgeServiceError("folder must be lowercase letters, digits and hyphens")

    brain_suggest.ensure_shareable(signal.statement, signal.body)

    replaces_id: uuid.UUID | None = None
    if signal.supersedes_claim_id:
        try:
            replaces_id = uuid.UUID(signal.supersedes_claim_id)
        except ValueError as exc:
            raise KnowledgeServiceError("supersedes_claim_id must be a canonical UUID") from exc

    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        existing = _existing_claim_for_source_ref(
            context.organization_id, signal.source_ref, using=alias
        )
        if existing is not None:
            return {
                "status": "duplicate_skipped",
                "signal_kind": signal.signal_kind,
                "source_ref": signal.source_ref,
                "page_id": str(existing.page_id),
                "slug": existing.page.slug,
                "claim_id": str(existing.id),
            }

        catalog_spec: dict[str, Any] = {
            "page_type": resolved_page_type,
            "confidence": "unverified",
            "last_verified": None,
            "review_ttl": signal.review_ttl,
            "visibility": signal.visibility,
            "visibility_team_key": signal.visibility_team_key,
            "visibility_roles": signal.visibility_roles,
            "supersedes": None,
            "source_refs": [],
            "decision_context": (
                signal.decision_context.model_dump(mode="json")
                if signal.decision_context is not None
                else None
            ),
        }

        if signal.signal_kind == "chunked_document":
            raw_doc = signal.body.strip() or signal.statement
            chunks = brain_ingest.ingest_chunked_source(
                raw_doc,
                source_ref=signal.source_ref,
                observed_on=as_of.date(),
                title_hint=signal.title,
            )
            created_pages: list[dict[str, Any]] = []
            previous_title: str | None = None
            for idx, chunk in enumerate(chunks, start=1):
                chunk_title = chunk.title_hint or (
                    signal.title if len(chunks) == 1 else f"{signal.title} (Part {idx})"
                )
                chunk_body = chunk.text
                if previous_title:
                    chunk_body = f" Continues from [[{previous_title}]].\n\n{chunk_body}".strip()
                proposal = _allocate_slug_and_propose(
                    context,
                    page_type=resolved_page_type,
                    title=chunk_title[:255],
                    base_slug=_slug_base(chunk_title, fallback=f"doc-part-{idx}"),
                    body=chunk_body,
                    as_of=as_of,
                    folder=resolved_folder,
                    category=category,
                    claims=[
                        {
                            "text": signal.statement if idx == 1 else chunk_title,
                            "source_ref": chunk.source_ref,
                            "observed_at": as_of,
                            "confidence": "",
                        }
                    ],
                    catalog_proposal=catalog_spec,
                )
                created_pages.append(
                    {
                        **proposal,
                        "source_ref": chunk.source_ref,
                        "title": chunk_title[:255],
                    }
                )
                previous_title = chunk_title[:255]
            first = created_pages[0]
            return {
                "status": first["status"],
                "signal_kind": signal.signal_kind,
                "page_id": first["page_id"],
                "slug": first["slug"],
                "page_type": resolved_page_type,
                "folder": resolved_folder,
                "chunk_count": len(created_pages),
                "chunks": created_pages,
            }

        body_text = signal.body.strip() or signal.statement
        if signal.decision_context is not None and "## Why we decided this" not in body_text:
            alternatives = (
                "\n".join(f"- {alt}" for alt in signal.decision_context.alternatives_considered)
                if signal.decision_context.alternatives_considered
                else "- None recorded"
            )
            body_text = (
                f"{body_text}\n\n"
                f"## Why we decided this\n{signal.decision_context.rationale}\n\n"
                f"## Alternatives considered\n{alternatives}"
            ).strip()

        proposal = _allocate_slug_and_propose(
            context,
            page_type=resolved_page_type,
            title=signal.title,
            base_slug=_slug_base(signal.title, fallback=signal.signal_kind.replace("_", "-")),
            body=body_text,
            as_of=as_of,
            folder=resolved_folder,
            category=category,
            claims=[
                {
                    "text": signal.statement,
                    "source_ref": signal.source_ref,
                    "observed_at": as_of,
                    "confidence": "",
                }
            ],
            catalog_proposal=catalog_spec,
        )
        replaced = None
        if replaces_id is not None:
            replaced = brain_supersede.propose_replacement(
                context,
                new_page_id=uuid.UUID(proposal["page_id"]),
                old_claim_id=replaces_id,
            )
        return {
            **proposal,
            "signal_kind": signal.signal_kind,
            "page_type": resolved_page_type,
            "folder": resolved_folder,
            "source_ref": signal.source_ref,
            "replaces": replaced,
        }


AUTO_INGEST_EXTERNAL_SIGNALS_FLAG = "brain_auto_ingest_external_signals"

_PROVIDER_SIGNAL_MAP: dict[str, SignalKind] = {
    "slack": "slack_thread",
    "slack_thread": "slack_thread",
    "fathom": "call_transcript",
    "gong": "call_transcript",
    "call_transcript": "call_transcript",
    "conversation_transcript": "call_transcript",
    "transcript": "call_transcript",
    "interaction_memory_publisher": "call_transcript",
    "interaction_record_evidence": "call_transcript",
    "decision_rationale": "call_transcript",
    "objection_raised": "call_transcript",
    "commitment_made": "call_transcript",
    "escalation_reason": "call_transcript",
    "next_step_stated": "call_transcript",
    "crm": "crm_outcome",
    "crm_outcome": "crm_outcome",
    "deal": "crm_outcome",
    "opportunity": "crm_outcome",
    "trainer": "trainer_signal",
    "trainer_signal": "trainer_signal",
    "pairwise": "trainer_signal",
}


def sync_accepted_revision_to_brain_signal(
    context: KnowledgeRequestContext,
    revision: Any,
    *,
    projection: Any,
) -> dict[str, Any] | None:
    """Auto-propose a BrainPage from an accepted external knowledge revision when enabled."""
    from users.models import Organization

    publisher_key = str(getattr(projection, "publisher_key", "") or "").strip()
    if publisher_key == "brain_page_publisher":
        return None
    org = Organization.objects.filter(id=context.organization_id).first()
    if org is None or (org.settings or {}).get(AUTO_INGEST_EXTERNAL_SIGNALS_FLAG) is not True:
        return None

    object_type = str(getattr(projection, "object_type", "") or "").lower().strip()
    claim_type = str(getattr(revision, "claim_type", "") or "").lower().strip()
    signal_kind: SignalKind | None = (
        _PROVIDER_SIGNAL_MAP.get(object_type)
        or _PROVIDER_SIGNAL_MAP.get(claim_type)
        or _PROVIDER_SIGNAL_MAP.get(publisher_key.lower())
    )
    if signal_kind is None:
        for prefix, mapped in _PROVIDER_SIGNAL_MAP.items():
            if (
                publisher_key.lower().startswith(prefix)
                or object_type.startswith(prefix)
                or claim_type.startswith(prefix)
            ):
                signal_kind = mapped
                break
    if signal_kind is None:
        return None

    payload = getattr(revision, "payload", None) or {}
    if not isinstance(payload, Mapping):
        return None
    subject_ref = str(getattr(projection, "subject_ref", "") or "external").strip()
    title = str(
        payload.get("title")
        or payload.get("display_name")
        or payload.get("name")
        or f"{signal_kind.replace('_', ' ').title()}: {subject_ref}"
    ).strip()[:255]
    statement = str(
        payload.get("text")
        or payload.get("statement")
        or payload.get("summary")
        or payload.get("value")
        or title
    ).strip()[:8_000]
    body = str(payload.get("body") or payload.get("markdown") or statement).strip()[:100_000]
    source_ref = f"{publisher_key}:{subject_ref}:{getattr(revision, 'id', '')}"[:512]
    signal_payload: dict[str, Any] = {
        "signal_kind": signal_kind,
        "title": title,
        "statement": statement,
        "body": body,
        "source_ref": source_ref,
    }
    subkind = claim_type if claim_type in _SUBKIND_PAGE_TYPE else (
        object_type if object_type in _SUBKIND_PAGE_TYPE else ""
    )
    if subkind:
        signal_payload["subkind"] = subkind

    alias = current_tenant_db_alias()
    try:
        with transaction.atomic(using=alias):
            return ingest_external_signal(
                context,
                signal_payload,
                observed_at=getattr(revision, "as_of", None),
            )
    except (KnowledgeServiceError, brain_review.BrainReviewConflict) as exc:
        logger.warning(
            "Skipping auto-ingest external Brain signal for publisher=%s subject=%s: %s",
            publisher_key,
            subject_ref,
            exc,
        )
        return None

