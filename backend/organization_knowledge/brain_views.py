"""HTTP surface for the Company Brain review queue, accepted reads and page history.

Every view builds its context from ``request.user`` with a ``user:<id>`` actor, so
an agent actor prefix can never be produced here. Admin-only routes resolve the
caller's org role and pass it to the domain gate as ``reviewer_role``; the domain
refuses again, so this layer is not the only check.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone as dt_timezone
import logging
import re
import uuid
from typing import Any, Callable, Mapping

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from users.access_roles import TENANT_ADMIN_ROLES, resolve_actor_platform_role
from users.permissions import IsOrganizationAdmin, IsOrganizationMember

from tenancy.connection_manager import current_tenant_db_alias

from . import (
    brain_core_pack,
    brain_external_ingest,
    brain_ingest,
    brain_owners,
    brain_reads,
    brain_review,
    brain_roles,
    brain_suggest,
    brain_supersede,
    business_pages,
)
from .access_grants import effective_access_grants
from .brain_notes import write_personal_note
from .consolidation import nightly_review_enabled, set_nightly_review_enabled
from .dreaming import dreaming_context, latest_nightly_report, nightly_report
from .schedule_families import DREAMING_UTC_HOUR
from .models import BrainPage
from .ports import PAGE_READER_UNAVAILABLE, page_reader_for
from .services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeAuthorizationError,
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
)

DECISIONS = ("accept", "dismiss")
MAX_REASON_CHARS = 2000
logger = logging.getLogger(__name__)


def _organization(request):
    return getattr(getattr(request.user, "profile", None), "organization", None)


def _context(request, *, operation: str, write: bool) -> KnowledgeRequestContext:
    organization = _organization(request)
    return KnowledgeRequestContext._build(
        organization=organization,
        actor_id=f"user:{request.user.id}",
        permission_scope=((READ_PERMISSION, WRITE_PERMISSION) if write else (READ_PERMISSION,)),
        purpose="Review and read the Company Brain.",
        request_id=f"brain:{operation}:{uuid.uuid4()}",
        access_grants=effective_access_grants(
            organization=organization,
            actor=request.user,
        ),
    )


def _reviewer_role(request) -> str | None:
    return resolve_actor_platform_role(actor=request.user, organization=_organization(request))


def _no_organization() -> Response:
    return Response(
        {"detail": "Organization access is required."}, status=status.HTTP_403_FORBIDDEN
    )


def _refusal(error: Exception) -> Response:
    if isinstance(error, KnowledgeNotFound):
        return Response({"detail": str(error)}, status=status.HTTP_404_NOT_FOUND)
    if isinstance(error, brain_review.BrainReviewConflict):
        return Response({"detail": str(error)}, status=status.HTTP_409_CONFLICT)
    if isinstance(error, KnowledgeAuthorizationError):
        return Response({"detail": str(error)}, status=status.HTTP_403_FORBIDDEN)
    return Response({"detail": str(error)}, status=status.HTTP_400_BAD_REQUEST)


def _uuid_or_none(value: Any, field: str) -> uuid.UUID | None:
    if value in (None, ""):
        return None
    try:
        return uuid.UUID(str(value))
    except ValueError as exc:
        raise KnowledgeServiceError(f"{field} must be an id") from exc


#: Guided Add Knowledge categories. Each names the Brain page type and its filing folder.
KNOWLEDGE_CATEGORIES: dict[str, tuple[str, str]] = {
    "company": (BrainPage.PageType.COMPANY, "company"),
    "products": (BrainPage.PageType.CONCEPT, "products"),
    "customers-and-icp": (BrainPage.PageType.SEGMENT, "customers-and-icp"),
    "messaging-and-voice": (BrainPage.PageType.CONCEPT, "messaging-and-voice"),
    "objections-and-competitors": (BrainPage.PageType.CONCEPT, "objections-and-competitors"),
    "playbooks": (BrainPage.PageType.PLAY, "playbooks"),
    "client-or-workspace": (BrainPage.PageType.ACCOUNT, "client-or-workspace"),
}
MAX_KNOWLEDGE_TITLE = 255
MAX_KNOWLEDGE_STATEMENT = 8_000
MAX_KNOWLEDGE_BODY = 20_000
MAX_SOURCE_REF = 512
_FOLDER = re.compile(r"^[a-z0-9][a-z0-9-]{0,99}$")


def _required_text(data: Mapping[str, object], field: str, *, max_length: int) -> str:
    value = str(data.get(field) or "").strip()
    if not value:
        raise KnowledgeServiceError(f"{field} is required")
    if len(value) > max_length:
        raise KnowledgeServiceError(f"{field} exceeds {max_length} characters")
    return value


def _observed_at(value: Any) -> datetime:
    """An ISO date or datetime, made timezone-aware at UTC. Never guessed."""

    if not isinstance(value, str) or not value.strip():
        raise KnowledgeServiceError("observed_at is required as YYYY-MM-DD or an ISO datetime")
    raw = value.strip()
    moment = parse_datetime(raw)
    if moment is None:
        day = parse_date(raw)
        if day is None:
            raise KnowledgeServiceError("observed_at must be YYYY-MM-DD or an ISO datetime")
        moment = datetime(day.year, day.month, day.day)
    if timezone.is_naive(moment):
        moment = moment.replace(tzinfo=dt_timezone.utc)
    return moment


def _knowledge_slug(title: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:160] or "knowledge"
    return base




class BrainDreamingReportView(APIView):
    """What the last recorded dreaming night changed, and why. Admin only.

    With ``?night=YYYY-MM-DD`` it reports that night. Without it, the most recent
    recorded night in a bounded window. A night that never ran is reported as
    ``not_run``; nothing is invented.
    """

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def get(self, request):
        if _organization(request) is None:
            return _no_organization()
        night = request.query_params.get("night")
        try:
            context = _context(request, operation="dreaming-report", write=False)
            if night:
                parsed = parse_date(night)
                if parsed is None:
                    raise KnowledgeServiceError("night must be YYYY-MM-DD")
                report = nightly_report(
                    dreaming_context(organization_id=context.organization_id, night=parsed),
                    night=parsed,
                )
                report = {**report, "checked_nights": [parsed.isoformat()]}
            else:
                report = latest_nightly_report(context)
            return Response(report)
        except KnowledgeServiceError as exc:
            return _refusal(exc)


class BrainDreamingSettingsView(APIView):
    """Read or change the workspace's nightly run setting. Administrator only.

    GET returns ``{"enabled": bool, "utc_hour": 2}``. PATCH takes exactly
    ``{"enabled": bool}`` and returns the stored value in the same shape. The switch is
    the one ``consolidation.FLAG`` both nightly families read, so turning it on here is
    what admits the dreaming night (and the Nightly review) to the scheduler; nothing
    else is written. An administrator's decision is the only way it changes.
    """

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def get(self, request):
        organization = _organization(request)
        if organization is None:
            return _no_organization()
        return Response(_nightly_settings(organization))

    def patch(self, request):
        organization = _organization(request)
        if organization is None:
            return _no_organization()
        data = request.data if isinstance(request.data, Mapping) else {}
        try:
            enabled = data.get("enabled")
            if not isinstance(enabled, bool):
                raise KnowledgeServiceError("enabled must be true or false")
            unknown = sorted(set(data) - {"enabled"})
            if unknown:
                raise KnowledgeServiceError(f"unknown field(s): {', '.join(unknown)}")
            stored = set_nightly_review_enabled(organization, enabled=enabled)
            return Response({"enabled": stored, "utc_hour": DREAMING_UTC_HOUR})
        except KnowledgeServiceError as exc:
            return _refusal(exc)


def _nightly_settings(organization) -> dict[str, Any]:
    return {
        "enabled": nightly_review_enabled(organization),
        "utc_hour": DREAMING_UTC_HOUR,
    }


def _observed_day(value: Any) -> date:
    """A calendar day. Blank means today. A day in the future is refused, not guessed."""

    if value in (None, ""):
        return timezone.localdate()
    parsed = parse_date(str(value).strip())
    if parsed is None:
        raise KnowledgeServiceError("observed_on must be a date like 2026-11-02")
    if parsed > timezone.localdate() + timedelta(days=1):
        raise KnowledgeServiceError("that date is in the future; use the day you learned it")
    return parsed


def _owner(request) -> dict[str, str]:
    organization = _organization(request)
    ref = f"user:{request.user.id}"
    return {"ref": ref, "name": brain_owners.owner_name(organization.id, ref)}


def _completion_for(organization):
    """The organisation's own model for Aria's suggestion. Tests replace this seam."""

    return brain_suggest.organization_completion(organization)


def _page_fetcher(organization) -> Callable[[str], str]:
    """Read one public page through the reader the owning surface registered.

    The reader is the Research engine's own fetch path (``ai_agents.brain_ports``): provider
    credentials come from the organisation's binding, the provider host is resolved to public
    addresses only and pinned, and the page's text comes back as markdown. Add Knowledge opens
    no connection to the page itself. With no reader registered the page is refused plainly.
    """

    def fetch(url: str) -> str:
        reader = page_reader_for(organization)
        if reader is None:
            raise brain_ingest.IngestError("page_unavailable", PAGE_READER_UNAVAILABLE)
        return reader(url)

    return fetch


def _placement(category: str, folder: str) -> dict[str, str]:
    page_type, _default = KNOWLEDGE_CATEGORIES[category]
    label = brain_suggest.CATEGORY_LABELS[category]
    return {
        "category": category,
        "folder": folder,
        "page_type": page_type,
        "label": f"Company Brain \u2192 {label} \u2192 {folder}",
    }


class BrainKnowledgePrepareView(APIView):
    """Read what a person brought (a block, a file, a call, a page) and suggest where it lives.

    Reads only: it writes nothing to the Brain. ``mode`` is ``paste``, ``file`` (multipart
    ``file``), ``transcript`` or ``page`` (``url``). The reply carries the cleaned source,
    Aria's suggestion (category, folder, title, one statement, personal or shared), any
    existing facts it duplicates or may contradict, and the owner by name.
    """

    permission_classes = [IsAuthenticated, IsOrganizationMember]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def post(self, request):
        organization = _organization(request)
        if organization is None:
            return _no_organization()
        data = request.data
        try:
            mode = str(data.get("mode") or "").strip()
            if mode not in brain_ingest.KINDS:
                raise KnowledgeServiceError("mode must be paste, file, transcript or page")
            observed_on = _observed_day(data.get("observed_on"))
            try:
                source = self._ingest(request, organization, mode, data, observed_on)
            except brain_ingest.IngestError as exc:
                return Response(
                    {"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST
                )
            context = _context(request, operation="knowledge-prepare", write=False)
            rows = brain_supersede.related_claim_rows(context)
            folders = brain_supersede.existing_folders(context)
            first_guess = brain_suggest.key_statement(source.text)
            completion, unavailable = _completion_for(organization)
            suggestion = brain_suggest.suggest(
                text=source.text,
                title_hint=source.title_hint,
                folders=folders,
                related=brain_suggest.relate(first_guess, rows),
                completion=completion,
                unavailable_reason=unavailable,
                organization_id=str(organization.id),
            )
            related = brain_suggest.relate(suggestion.statement, rows)
            return Response(
                {
                    "source": source.as_dict(),
                    "suggestion": suggestion.as_dict(),
                    "placement": _placement(suggestion.category, suggestion.folder),
                    "related": [fact.as_dict() for fact in related],
                    "owner": _owner(request),
                }
            )
        except KnowledgeServiceError as exc:
            return _refusal(exc)

    @staticmethod
    def _ingest(request, organization, mode, data, observed_on):
        if mode == "file":
            upload = request.FILES.get("file")
            if upload is None:
                raise brain_ingest.IngestError("empty", "Choose a file to add.")
            if upload.size > brain_ingest.MAX_UPLOAD_BYTES:
                raise brain_ingest.IngestError(
                    "too_large",
                    f"That file is {upload.size / 1_000_000:.1f} MB. The limit is "
                    f"{brain_ingest.MAX_UPLOAD_BYTES // 1_000_000} MB. Upload the part that matters.",
                )
            return brain_ingest.ingest_file(
                upload.name,
                upload.read(),
                observed_on=observed_on,
                content_type=str(upload.content_type or ""),
            )
        if mode == "page":
            return brain_ingest.ingest_page(
                str(data.get("url") or ""), observed_on=observed_on, fetch=_page_fetcher(organization)
            )
        text = str(data.get("text") or "")
        if mode == "transcript":
            return brain_ingest.ingest_transcript(
                text, observed_on=observed_on, call_title=str(data.get("title") or "")
            )
        return brain_ingest.ingest_paste(text, observed_on=observed_on)


class BrainKnowledgeProposalView(APIView):
    """A person's guided Add Knowledge. Shared knowledge is a proposal only; personal stays private.

    The body must carry an explicit ``approved: true`` (the person chose to save it), a
    statement, where it came from, and when it was observed. The owner is the signed-in
    member. ``scope`` is ``shared`` (default) or ``personal``:

    * ``shared`` writes a ``proposed`` page and claim. An admin still accepts it in the
      review queue; nothing here accepts. A statement that reads as the person's own
      preference is refused for the shared Brain, and an exact repeat of a fact already in
      the Brain (or already waiting) is refused rather than duplicated.
      ``supersedes_claim_id`` records that the new fact replaces an accepted one; the old
      one is retired only by a separate admin decision.
    * ``personal`` writes to the caller's private notepad, never the shared Brain.
    """

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def post(self, request):
        organization = _organization(request)
        if organization is None:
            return _no_organization()
        data = request.data if isinstance(request.data, Mapping) else {}
        try:
            if "signal_kind" in data:
                if _reviewer_role(request) not in TENANT_ADMIN_ROLES | {"user", "member"}:
                    return _refusal(
                        KnowledgeAuthorizationError("Membership is required to ingest a signal.")
                    )
                observed_raw = data.get("observed_at")
                observed = _observed_at(observed_raw) if observed_raw is not None else None
                payload = {k: v for k, v in data.items() if k != "observed_at"}
                result = brain_external_ingest.ingest_external_signal(
                    _context(request, operation="external-ingest", write=True),
                    payload,
                    observed_at=observed,
                )
                return Response(result, status=status.HTTP_201_CREATED)
            if data.get("approved") is not True:
                raise KnowledgeServiceError(
                    "explicit approval is required before shared knowledge is proposed"
                )
            scope = str(data.get("scope") or "shared").strip()
            if scope not in ("shared", "personal"):
                raise KnowledgeServiceError("scope must be shared or personal")
            category = str(data.get("category") or "").strip()
            if category not in KNOWLEDGE_CATEGORIES:
                raise KnowledgeServiceError(
                    "category must be one of " + ", ".join(sorted(KNOWLEDGE_CATEGORIES))
                )
            page_type, default_folder = KNOWLEDGE_CATEGORIES[category]
            explicit_page_type = str(data.get("page_type") or "").strip()
            if explicit_page_type:
                if explicit_page_type not in business_pages.PAGE_CATALOG:
                    raise KnowledgeServiceError(
                        "page_type must be one of " + ", ".join(sorted(business_pages.PAGE_CATALOG))
                    )
                page_type = explicit_page_type
            title = _required_text(data, "title", max_length=MAX_KNOWLEDGE_TITLE)
            statement = _required_text(data, "statement", max_length=MAX_KNOWLEDGE_STATEMENT)
            body = str(data.get("body") or "").strip()
            chunk_overflow = data.get("chunk_overflow") is True
            if len(body) > MAX_KNOWLEDGE_BODY and not chunk_overflow:
                raise KnowledgeServiceError(f"body exceeds {MAX_KNOWLEDGE_BODY} characters")
            if scope == "personal":
                note = write_personal_note(
                    organization=organization,
                    user=request.user,
                    title=title,
                    text="\n\n".join(part for part in (statement, body[:MAX_KNOWLEDGE_BODY]) if part),
                )
                return Response(
                    {**note, "scope": "personal", "owner": _owner(request)},
                    status=status.HTTP_201_CREATED,
                )
            source_ref = _required_text(data, "source_ref", max_length=MAX_SOURCE_REF)
            observed_at = _observed_at(data.get("observed_at"))
            folder = str(data.get("folder") or default_folder).strip()
            if not _FOLDER.fullmatch(folder):
                raise KnowledgeServiceError(
                    "folder must be lowercase letters, digits and hyphens"
                )
            catalog_proposal_spec: dict[str, Any] | None = None
            if any(
                k in data
                for k in (
                    "page_type",
                    "visibility",
                    "visibility_team_key",
                    "visibility_roles",
                    "review_ttl",
                    "last_verified",
                    "confidence",
                    "supersedes",
                    "decision_context",
                )
            ):
                catalog_proposal_spec = {
                    "page_type": page_type,
                    "confidence": str(data.get("confidence") or "unverified").strip() or "unverified",
                    "last_verified": data.get("last_verified"),
                    "review_ttl": data.get("review_ttl"),
                    "visibility": str(data.get("visibility") or "org").strip() or "org",
                    "visibility_team_key": str(data.get("visibility_team_key") or "").strip(),
                    "visibility_roles": list(data.get("visibility_roles") or []),
                    "supersedes": data.get("supersedes"),
                    "source_refs": list(data.get("source_refs") or []),
                    "decision_context": data.get("decision_context"),
                }
                business_pages.parse_catalog_proposal(catalog_proposal_spec)
            if chunk_overflow and len(body) > MAX_KNOWLEDGE_BODY:
                chunk_result = brain_external_ingest.ingest_external_signal(
                    _context(request, operation="knowledge-propose-chunked", write=True),
                    {
                        "signal_kind": "chunked_document",
                        "category": category,
                        "title": title,
                        "statement": statement,
                        "body": body,
                        "source_ref": source_ref,
                        "page_type": page_type,
                        "folder": folder,
                        "visibility": str(data.get("visibility") or "org").strip() or "org",
                        "review_ttl": data.get("review_ttl"),
                    },
                    observed_at=observed_at,
                )
                return Response(
                    {
                        **chunk_result,
                        "scope": "shared",
                        "placement": {"category": category, "folder": folder, "page_type": page_type},
                        "owner": _owner(request),
                        "source_ref": source_ref,
                        "observed_at": observed_at.isoformat(),
                    },
                    status=status.HTTP_201_CREATED,
                )
            brain_suggest.ensure_shareable(statement, body)
            replaces = _uuid_or_none(data.get("supersedes_claim_id"), "supersedes_claim_id")
            context = _context(request, operation="knowledge-propose", write=True)
            # Reading what is already there needs a read scope; the write context cannot.
            read_context = _context(request, operation="knowledge-duplicates", write=False)
            repeats = [
                fact
                for fact in brain_suggest.relate(
                    statement, brain_supersede.related_claim_rows(read_context)
                )
                if fact.relation == "duplicate"
            ]
            if repeats:
                where = "is already waiting for review" if repeats[0].status == "proposed" else "is already in the Brain"
                raise brain_review.BrainReviewConflict(
                    f"This {where}: \u201c{repeats[0].text[:140]}\u201d "
                    f"(\u201c{repeats[0].page_title}\u201d). Nothing was added."
                )
            base_slug = _knowledge_slug(title)
            replaced: dict[str, Any] | None = None
            with transaction.atomic(using=current_tenant_db_alias()):
                for suffix in range(1, 50):
                    try:
                        result = brain_review.propose_page(
                            context,
                            page_type=page_type,
                            title=title,
                            slug=base_slug if suffix == 1 else f"{base_slug}-{suffix}",
                            body=body,
                            as_of=observed_at,
                            author_kind=BrainPage.AuthorKind.MEMBER,
                            author_ref=context.actor_id,
                            folder=folder,
                            category=category,
                            claims=[
                                {
                                    "text": statement,
                                    "source_ref": source_ref,
                                    "observed_at": observed_at,
                                    "confidence": "",
                                }
                            ],
                            catalog_proposal=catalog_proposal_spec,
                        )
                        break
                    except brain_review.BrainReviewConflict:
                        continue
                else:
                    raise KnowledgeServiceError("could not find a free page slug")
                if replaces is not None:
                    replaced = brain_supersede.propose_replacement(
                        context,
                        new_page_id=uuid.UUID(result["page_id"]),
                        old_claim_id=replaces,
                    )
            return Response(
                {
                    **result,
                    "scope": "shared",
                    "placement": {"category": category, "folder": folder, "page_type": page_type},
                    "owner": _owner(request),
                    "source_ref": source_ref,
                    "observed_at": observed_at.isoformat(),
                    "replaces": replaced,
                },
                status=status.HTTP_201_CREATED,
            )
        except KnowledgeServiceError as exc:
            return _refusal(exc)


class BrainRetirementQueueView(APIView):
    """Accepted facts that a newer fact says it replaces, waiting for an admin. Admin only."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def get(self, request):
        organization = _organization(request)
        if organization is None:
            return _no_organization()
        try:
            rows = brain_supersede.pending_retirements(
                _context(request, operation="retirement-queue", write=False)
            )
            names = brain_owners.owner_names(
                organization.id, [row["replacement"]["author_ref"] for row in rows]
            )
            for row in rows:
                ref = row["replacement"]["author_ref"]
                row["replacement"]["author_name"] = names.get(ref, brain_owners.UNKNOWN_OWNER)
            return Response({"retirements": rows})
        except KnowledgeServiceError as exc:
            return _refusal(exc)


class BrainRetirementDecisionView(APIView):
    """Retire an outdated fact, or keep both: ``{claim_id, decision: retire|keep, reason?}``."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request):
        if _organization(request) is None:
            return _no_organization()
        data = request.data if isinstance(request.data, Mapping) else {}
        try:
            claim_id = _uuid_or_none(data.get("claim_id"), "claim_id")
            if claim_id is None:
                raise KnowledgeServiceError("claim_id is required")
            reason = str(data.get("reason") or "").strip()
            if len(reason) > MAX_REASON_CHARS:
                raise KnowledgeServiceError(f"reason exceeds {MAX_REASON_CHARS} characters")
            return Response(
                brain_supersede.decide_retirement(
                    _context(request, operation="retirement-decision", write=True),
                    claim_id=claim_id,
                    decision=str(data.get("decision") or ""),
                    reviewer_role=_reviewer_role(request),
                    reason=reason,
                )
            )
        except KnowledgeServiceError as exc:
            return _refusal(exc)


@dataclass(frozen=True)
class ReviewAddress:
    page_id: uuid.UUID | None
    page_slug: str | None
    claim_id: uuid.UUID | None
    edit_id: uuid.UUID | None
    with_claims: bool | None

    @classmethod
    def parse(cls, data: Mapping[str, object], *, query: bool) -> ReviewAddress:
        page_id = _uuid_or_none(data.get("page_id"), "page_id")
        slug = data.get("page_slug")
        if slug is not None and (not isinstance(slug, str) or not slug.strip()):
            raise KnowledgeServiceError("page_slug must be a nonempty string")
        page_slug = slug.strip() if isinstance(slug, str) else None
        if page_id is None and not page_slug:
            raise KnowledgeServiceError("page_id or page_slug is required")
        claim_id = _uuid_or_none(data.get("claim_id"), "claim_id")
        edit_id = _uuid_or_none(data.get("edit_id"), "edit_id")
        if claim_id is not None and edit_id is not None:
            raise KnowledgeServiceError("accept one proposal at a time: a claim or an edit")
        with_claims = None
        if "with_claims" in data:
            raw = data["with_claims"]
            if claim_id is not None or edit_id is not None:
                raise KnowledgeServiceError("with_claims is only valid for a page proposal")
            if query:
                if raw not in ("true", "false"):
                    raise KnowledgeServiceError("with_claims must be true or false")
                with_claims = raw == "true"
            else:
                if not isinstance(raw, bool):
                    raise KnowledgeServiceError("with_claims must be a boolean")
                with_claims = raw
        return cls(page_id, page_slug, claim_id, edit_id, with_claims)


def _resolve_page_id(request, address: ReviewAddress) -> uuid.UUID:
    if address.page_id is not None:
        return address.page_id
    page = brain_reads.read_accepted_page(
        _context(request, operation="review-page", write=False),
        slug=address.page_slug,
    )
    return uuid.UUID(page["id"])


class BrainProposalPreviewView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response

    def get(self, request):
        if _organization(request) is None:
            return _no_organization()
        try:
            address = ReviewAddress.parse(request.query_params, query=True)
            return Response(
                brain_review.proposal_preview(
                    _context(request, operation="proposal-preview", write=False),
                    page_id=_resolve_page_id(request, address),
                    page_slug=address.page_slug,
                    claim_id=address.claim_id,
                    edit_id=address.edit_id,
                    with_claims=address.with_claims,
                    reviewer_role=_reviewer_role(request),
                )
            )
        except KnowledgeServiceError as exc:
            return _refusal(exc)


class BrainReviewQueueView(APIView):
    """Pending proposals: pages, claims on accepted pages, and edits. Admin only.

    ``?q=``, ``?group=`` and ``?page_type=`` narrow the queue before its per-list
    cap; the response states the true waiting count and the per-group page counts.
    """

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def get(self, request):
        if _organization(request) is None:
            return _no_organization()
        try:
            context = _context(request, operation="review-queue", write=False)
            queue = brain_review.review_queue(
                context,
                query=request.query_params.get("q", ""),
                group=request.query_params.get("group", ""),
                page_type=request.query_params.get("page_type", ""),
            )
            organization = _organization(request)
            names = brain_owners.owner_names(
                organization.id,
                [page["author_ref"] for page in queue["pages"]]
                + [str(edit.get("proposed_by") or "") for edit in queue["edits"]],
            )
            claim_ids = [claim["claim_id"] for page in queue["pages"] for claim in page["claims"]]
            claim_ids += [claim["claim_id"] for claim in queue["claims"]]
            replaces = brain_supersede.replacement_notes(context, claim_ids)
            for page in queue["pages"]:
                page["author_name"] = names.get(page["author_ref"], brain_owners.UNKNOWN_OWNER)
                for claim in page["claims"]:
                    claim["replaces"] = replaces.get(claim["claim_id"])
            for claim in queue["claims"]:
                claim["replaces"] = replaces.get(claim["claim_id"])
            for edit in queue["edits"]:
                edit["proposed_by_name"] = names.get(
                    str(edit.get("proposed_by") or ""), brain_owners.UNKNOWN_OWNER
                )
            return Response(queue)
        except KnowledgeServiceError as exc:
            return _refusal(exc)


class BrainReviewDecisionView(APIView):
    """Accept or dismiss one proposal: ``{decision, page_id | page_slug, claim_id?, edit_id?, reason?}``."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request):
        if _organization(request) is None:
            return _no_organization()
        data = request.data if isinstance(request.data, Mapping) else {}
        decision = data.get("decision")
        reason = str(data.get("reason") or "").strip()
        try:
            if decision not in DECISIONS:
                raise KnowledgeServiceError("decision must be accept or dismiss")
            if len(reason) > MAX_REASON_CHARS:
                raise KnowledgeServiceError(f"reason exceeds {MAX_REASON_CHARS} characters")
            if decision == "dismiss" and not reason:
                raise KnowledgeServiceError("a reason is required to dismiss a proposal")
            address = ReviewAddress.parse(data, query=False)
            context = _context(request, operation=f"review-{decision}", write=True)
            page_id = _resolve_page_id(request, address)
            role = _reviewer_role(request)
            if decision == "accept":
                result = brain_review.accept(
                    context,
                    page_id=page_id,
                    claim_id=address.claim_id,
                    edit_id=address.edit_id,
                    page_slug=address.page_slug,
                    reviewer_role=role,
                    with_claims=address.with_claims,
                    preview_token=data.get("preview_token"),
                    base_version=data.get("base_version"),
                )
            else:
                result = brain_review.dismiss(
                    context,
                    page_id=page_id,
                    claim_id=address.claim_id,
                    edit_id=address.edit_id,
                    page_slug=address.page_slug,
                    reason=reason,
                    reviewer_role=role,
                )
            return Response({"decision": decision, **result})
        except KnowledgeServiceError as exc:
            return _refusal(exc)


class BrainPageListView(APIView):
    """Accepted pages (title and slug first), so a person can open one's history. Member read."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def post(self, request):
        from django.utils import timezone
        from pydantic import BaseModel, ConfigDict, Field, ValidationError

        from .business_pages import BusinessMetadata, CatalogPageProposal

        class ProposalInput(BaseModel):
            model_config = ConfigDict(extra="forbid", strict=True)
            title: str = Field(min_length=1, max_length=255)
            body: str = Field(min_length=1, max_length=50000)
            business_metadata: BusinessMetadata

        class CatalogProposalInput(BaseModel):
            model_config = ConfigDict(extra="forbid", strict=True)
            title: str = Field(min_length=1, max_length=255)
            body: str = Field(min_length=1, max_length=50000)
            catalog_proposal: CatalogPageProposal
            folder: str = Field(default="", max_length=100)

        if _organization(request) is None:
            return _no_organization()
        if _reviewer_role(request) not in TENANT_ADMIN_ROLES | {"user"}:
            return _refusal(KnowledgeAuthorizationError("Membership is required to propose a page."))
        try:
            raw_data = request.data if isinstance(request.data, Mapping) else {}
            if "catalog_proposal" in raw_data and "business_metadata" not in raw_data:
                catalog_input = CatalogProposalInput.model_validate(raw_data)
                if not catalog_input.title.strip() or not catalog_input.body.strip():
                    raise KnowledgeServiceError("Title and body must contain text.")
                ptype = catalog_input.catalog_proposal.page_type
                result = brain_review.propose_page(
                    _context(request, operation="propose-page", write=True),
                    page_type=ptype,
                    title=catalog_input.title.strip(),
                    body=catalog_input.body,
                    slug=f"{ptype}-{uuid.uuid4().hex}",
                    as_of=timezone.now(),
                    author_kind="member",
                    folder=catalog_input.folder.strip(),
                    catalog_proposal=catalog_input.catalog_proposal.model_dump(mode="json"),
                )
                return Response(result, status=status.HTTP_201_CREATED)
            proposal = ProposalInput.model_validate(request.data)
            if not proposal.title.strip() or not proposal.body.strip():
                raise KnowledgeServiceError("Title and body must contain text.")
            result = brain_review.propose_page(
                _context(request, operation="propose-page", write=True),
                page_type="concept", title=proposal.title.strip(), body=proposal.body,
                slug=f"voice-and-rules-{uuid.uuid4().hex}", as_of=timezone.now(),
                author_kind="member",
                business_metadata=proposal.business_metadata.model_dump(mode="json"),
            )
            return Response(result, status=status.HTTP_201_CREATED)
        except ValidationError as exc:
            return _refusal(KnowledgeServiceError(str(exc)))
        except KnowledgeServiceError as exc:
            return _refusal(exc)

    def get(self, request):
        if _organization(request) is None:
            return _no_organization()
        try:
            pages = brain_reads.list_accepted_pages(
                _context(request, operation="pages", write=False)
            )
            return Response({"pages": pages})
        except KnowledgeServiceError as exc:
            return _refusal(exc)


class BrainPageView(APIView):
    """One accepted page with its accepted claims. Member read; anything else is 404."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request, slug):
        if _organization(request) is None:
            return _no_organization()
        try:
            return Response(
                brain_reads.read_accepted_page(
                    _context(request, operation="page", write=False), slug=slug
                )
            )
        except KnowledgeServiceError as exc:
            return _refusal(exc)


class BrainPageHistoryView(APIView):
    """Revisions of an accepted page, newest first. Member read."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request, slug):
        if _organization(request) is None:
            return _no_organization()
        try:
            rows = brain_reads.accepted_page_history(
                _context(request, operation="page-history", write=False), slug=slug
            )
            return Response({"slug": slug, "revisions": rows})
        except KnowledgeServiceError as exc:
            return _refusal(exc)


class BrainPageRestoreView(APIView):
    """Restore an earlier revision as a NEW revision: ``{version, reason?}``. Admin only."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request, slug):
        if _organization(request) is None:
            return _no_organization()
        data = request.data if isinstance(request.data, Mapping) else {}
        try:
            version = data.get("version")
            if isinstance(version, bool) or not isinstance(version, int) or version < 1:
                raise KnowledgeServiceError("version must be a positive whole number")
            reason = str(data.get("reason") or "").strip()
            if len(reason) > MAX_REASON_CHARS:
                raise KnowledgeServiceError(f"reason exceeds {MAX_REASON_CHARS} characters")
            return Response(
                brain_review.restore_revision(
                    _context(request, operation="restore", write=True),
                    slug=slug,
                    version=version,
                    reason=reason,
                    reviewer_role=_reviewer_role(request),
                )
            )
        except KnowledgeServiceError as exc:
            return _refusal(exc)


class BrainPageRoleView(APIView):
    """Make one role the current role of an accepted page: ``{role}``. Administrator only.

    This is the decision route for a role. A role is not part of a page edit (title and
    body), so the proposal path that carries edits cannot carry it. The role entry records
    who decided it, and only an accepted role serves a read or groups the library.
    """

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request, slug):
        if _organization(request) is None:
            return _no_organization()
        data = request.data if isinstance(request.data, Mapping) else {}
        try:
            role = data.get("role")
            if not isinstance(role, str) or not role.strip():
                raise KnowledgeServiceError("role is required")
            return Response(
                brain_roles.set_page_role(
                    _context(request, operation="page-role", write=True),
                    slug=slug,
                    role=role,
                    reviewer_role=_reviewer_role(request),
                )
            )
        except KnowledgeServiceError as exc:
            return _refusal(exc)


class BrainExternalIngestView(APIView):
    """Read-only catalog of supported external signal kinds and subkinds; POST intake routes through BrainKnowledgeProposalView."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request):
        from typing import get_args

        if _organization(request) is None:
            return _no_organization()
        return Response(
            {
                "signal_kinds": list(get_args(brain_external_ingest.SignalKind)),
                "subkinds": sorted(brain_external_ingest._SUBKIND_PAGE_TYPE),
                "post_endpoint": "/api/v1/organization-knowledge/brain/knowledge/",
            }
        )


class BrainCorePackView(APIView):
    """Inspect the organization's Always-On Core Pack, token budget, and eligible Tier-0 candidates."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request):
        organization = _organization(request)
        if organization is None:
            return _no_organization()
        try:
            context = _context(request, operation="core-pack", write=False)
            pack = brain_core_pack.read_core_pack(context).to_mapping()
            from .brain_visibility import page_is_visible, reader_identity
            from .models import TIER_0_TYPES
            from .services import _bind_database_scope

            alias = current_tenant_db_alias()
            reader = reader_identity(context)
            candidates: list[dict[str, Any]] = []
            with transaction.atomic(using=alias):
                _bind_database_scope(context, using=alias)
                for row in (
                    BrainPage.objects.using(alias)
                    .for_organization(organization.id)
                    .filter(status=BrainPage.Status.ACCEPTED, page_type__in=sorted(TIER_0_TYPES))
                    .order_by("page_type", "slug")
                ):
                    if row.page_type == "goal-metric" and brain_core_pack._dated_goal_metric(row):
                        continue
                    if not page_is_visible(row, reader, organization=organization)[0]:
                        continue
                    candidates.append(
                        {
                            "page_id": str(row.id),
                            "slug": row.slug,
                            "title": row.title,
                            "page_type": row.page_type,
                            "always_on": bool(row.always_on),
                            "tokens": brain_core_pack.measure_page(row),
                        }
                    )
            org_settings = getattr(organization, "settings", None) or {}
            return Response(
                {
                    **pack,
                    "drafts_enabled": org_settings.get("brain_core_pack_in_drafts") is True,
                    "publish_on_accept_enabled": org_settings.get("brain_publish_on_accept") is True,
                    "eligible_candidates": candidates,
                }
            )
        except KnowledgeServiceError as exc:
            return _refusal(exc)


class BrainPageAlwaysOnView(APIView):
    """Toggle whether an accepted Tier-0 Brain page is included in the Always-On Core Pack. Admin only."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request, slug):
        organization = _organization(request)
        if organization is None:
            return _no_organization()
        data = request.data if isinstance(request.data, Mapping) else {}
        always_on = data.get("always_on")
        if not isinstance(always_on, bool):
            return _refusal(KnowledgeServiceError("always_on must be true or false"))
        replace_existing = data.get("replace_existing") is True
        try:
            alias = current_tenant_db_alias()
            context = _context(request, operation="page-always-on", write=True)
            from .brain_visibility import page_is_visible, reader_identity
            from .services import _bind_database_scope

            with transaction.atomic(using=alias):
                _bind_database_scope(context, using=alias)
                reader = reader_identity(context)
                page = (
                    BrainPage.objects.using(alias)
                    .for_organization(organization.id)
                    .select_for_update()
                    .filter(slug=str(slug or "").strip(), status=BrainPage.Status.ACCEPTED)
                    .first()
                )
                if page is None or not page_is_visible(page, reader, organization=organization)[0]:
                    raise KnowledgeNotFound("no accepted page with that slug")
                replaced_slug: str | None = None
                if always_on and replace_existing:
                    existing = (
                        BrainPage.objects.using(alias)
                        .for_organization(organization.id)
                        .select_for_update()
                        .filter(
                            status=BrainPage.Status.ACCEPTED,
                            page_type=page.page_type,
                            always_on=True,
                        )
                        .exclude(id=page.id)
                        .first()
                    )
                    if existing is not None:
                        if not page_is_visible(existing, reader, organization=organization)[0]:
                            raise KnowledgeServiceError(
                                f"another {page.page_type!r} page outside your visibility scope already carries the always-on mark"
                            )
                        replaced_slug = existing.slug
                        brain_core_pack.mark_always_on(
                            context, page_id=existing.id, always_on=False
                        )
                updated = brain_core_pack.mark_always_on(
                    context, page_id=page.id, always_on=always_on
                )
            read_ctx = _context(request, operation="core-pack-after-toggle", write=False)
            pack = brain_core_pack.read_core_pack(read_ctx)
            return Response(
                {
                    **updated,
                    "replaced_slug": replaced_slug,
                    "core_token_count": pack.token_count,
                    "core_token_cap": pack.cap,
                }
            )
        except KnowledgeServiceError as exc:
            return _refusal(exc)


class BrainPageVerifyView(APIView):
    """Stamp or clear human verification (last_verified + review_ttl) on an accepted Brain page. Admin or delegated domain owner."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def post(self, request, slug):
        if _organization(request) is None:
            return _no_organization()
        data = request.data if isinstance(request.data, Mapping) else {}
        try:
            verified = data.get("verified", True)
            ttl = data.get("review_ttl")
            reason = str(data.get("reason") or "").strip()
            if len(reason) > MAX_REASON_CHARS:
                raise KnowledgeServiceError(f"reason exceeds {MAX_REASON_CHARS} characters")
            return Response(
                brain_review.verify_accepted_page(
                    _context(request, operation="page-verify", write=True),
                    slug=slug,
                    verified=verified,
                    review_ttl=ttl,
                    reason=reason,
                    reviewer_role=_reviewer_role(request),
                )
            )
        except KnowledgeServiceError as exc:
            return _refusal(exc)


class BrainDreamingApplyLinksView(APIView):
    """Batch-accept unheld nightly dreaming link-tending proposals while leaving held conflicts untouched."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request):
        if _organization(request) is None:
            return _no_organization()
        data = request.data if isinstance(request.data, Mapping) else {}
        try:
            limit = data.get("limit", 50)
            return Response(
                brain_review.accept_pending_tending_links(
                    _context(request, operation="dreaming-apply-links", write=True),
                    reviewer_role=_reviewer_role(request),
                    limit=limit,
                )
            )
        except KnowledgeServiceError as exc:
            return _refusal(exc)



