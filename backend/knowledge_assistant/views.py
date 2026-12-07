"""Authenticated, same-origin endpoints for the assistant Knowledge surface.

Six routes, each one an operation an assistant turn actually takes:

``GET  scope/``            what this reader may mount and why, and which profile governs
``POST query/``            a grounded read, returning citations and a receipt
``POST finder/``           one governed finder call: judged entry points, citations, receipt
``POST follow-up/``        the cited page read again BY ID, plus a dispute's reply
``POST proposals/``        a proposal for review, which is never accepted here
``GET  receipts/``         the append-only log of what this reader did
``GET  receipts/<id>/``    one receipt

Three rules hold across every route:

* The tenant comes from the request's own binding
  (``users.permissions.effective_request_organization``), never from a payload.
  A payload names an operand; it never names an authority. The Context Profile
  lens is resolved from that tenant's own selected profile by ``resolve_
  assistant_scope``; no route accepts a lens, a grant or a profile reference.
* A POST that only reads uses ``IsOrganizationMemberViewerWriteExempt``: refusing
  a viewer a search would be wrong, and the source lists exactly this kind of
  POST-shaped read as exempt.
* A refusal is typed and carries a code the surface can render. An empty answer is
  ``200`` with ``status: "empty"`` and a sentence saying so, because "nothing
  recorded" is a result, not an error.
"""

from __future__ import annotations

import uuid
from typing import Any

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from organization_knowledge.services import (
    KnowledgeAuthorizationError,
    KnowledgeNotFound,
    KnowledgeServiceError,
)
from users.permissions import (
    IsOrganizationMember,
    IsOrganizationMemberViewerWriteExempt,
    effective_request_organization,
)

from .budget import (
    MAX_PROPOSALS_PER_CONVERSATION,
    MAX_SEARCH_CALLS_PER_CONVERSATION,
    SEARCH_BUDGET_EXHAUSTED,
    SEARCH_KINDS,
    search_allowance,
)
from .citations import citation_for_page, cited_pages
from organization_knowledge.current_evidence import current_claims
from .finder import DEFAULT_ENTRY_LIMIT, FINDER_OPERATION, FinderReading, find_entries
from .followups import answer_followup
from .mounts import assistant_mounts
from .proposals import (
    PERSONAL_PREFERENCE_DETECTED,
    PROPOSAL_LIMIT_REACHED,
    PersonalPreferenceRefused,
    ProposalLimitRefused,
    clean_proposal,
    read_page_after_proposal,
    submit_proposal,
)
from .receipts import (
    count_operations,
    elapsed_ms,
    find_by_request_id,
    list_receipts,
    read_receipt,
    receipt_payload,
    record_receipt,
    stopwatch,
)
from .retrieval import (
    DEFAULT_CITATION_LIMIT,
    SearchAllowanceExhausted,
    answer_question,
    page_for_citation,
    question_hash,
)
from .scope import (
    ASSISTANT_FINDER_PURPOSE,
    ASSISTANT_FOLLOWUP_PURPOSE,
    ASSISTANT_PROPOSAL_PURPOSE,
    ASSISTANT_READ_PURPOSE,
    MAX_QUESTION_CHARS,
    AssistantScope,
    resolve_assistant_scope,
)
from .serializers import (
    MAX_FOLLOWUP_ANSWER_CHARS,
    FinderSerializer,
    FollowUpSerializer,
    ProposalSerializer,
    QuerySerializer,
    ReceiptListSerializer,
)

#: How many cited pages one follow-up re-reads. The source quotes at most three.
MAX_FOLLOWUP_PAGES = 3


class AssistantAPIView(APIView):
    """Shared behaviour: the authenticated tenant, and typed refusals."""

    permission_classes = [IsAuthenticated]

    def scope(self, request) -> AssistantScope:
        organization = effective_request_organization(request)
        if organization is None:
            raise KnowledgeAuthorizationError("this account has no organization to read for")
        return resolve_assistant_scope(organization=organization, user=request.user)

    @staticmethod
    def request_id(serializer_value: str) -> str:
        return str(serializer_value or "").strip() or f"assistant:{uuid.uuid4().hex}"

    @staticmethod
    def failure(exc: Exception) -> Response:
        """Map a service refusal onto the one HTTP shape the surface renders."""

        if isinstance(exc, SearchAllowanceExhausted):
            return Response(
                {
                    "error": {
                        "code": SEARCH_BUDGET_EXHAUSTED,
                        "message": str(exc),
                    },
                    "allowance": exc.allowance.as_payload(),
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        if isinstance(exc, ProposalLimitRefused):
            return Response(
                {"error": {"code": PROPOSAL_LIMIT_REACHED, "message": str(exc)}},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        if isinstance(exc, PersonalPreferenceRefused):
            return Response(
                {"error": {"code": PERSONAL_PREFERENCE_DETECTED, "message": str(exc)}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if isinstance(exc, KnowledgeNotFound):
            return Response(
                {"error": {"code": "not_found", "message": str(exc)}},
                status=status.HTTP_404_NOT_FOUND,
            )
        if isinstance(exc, KnowledgeAuthorizationError):
            return Response(
                {"error": {"code": "unauthorized", "message": str(exc)}},
                status=status.HTTP_403_FORBIDDEN,
            )
        if isinstance(exc, KnowledgeServiceError):
            return Response(
                {"error": {"code": "invalid_request", "message": str(exc)}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        raise exc


class AssistantScopeView(AssistantAPIView):
    """What this reader may do, and the reason for every control that is disabled.

    The three surface flags the caller sends describe the SURFACE (whether it
    mounted a knowledge view, whether this turn is already grounded, whether it is
    a builder turn). They are not authorization: they decide which control to
    disable and which sentence to show. Every route below re-checks the reader's
    own scope, so a caller that lies about a flag gains nothing.
    """

    def get(self, request):
        try:
            scope = self.scope(request)
        except KnowledgeServiceError as exc:
            return self.failure(exc)
        mounts = assistant_mounts(
            authenticated=bool(getattr(request.user, "is_authenticated", False)),
            wiki_mounted=_flag(request, "wiki_mounted"),
            knowledge_grounded=_flag(request, "knowledge_grounded"),
            sequence_builder_surface=_flag(request, "sequence_builder_surface"),
        )
        return Response(
            {
                "reader": {
                    "actor_id": scope.actor_id,
                    "access_grants_count": len(scope.access_grants),
                },
                # The profile that governs this reader's searches, resolved from
                # the organization's own selected default. When it did not resolve
                # the reason is a code, and ``finder.admitted`` is false.
                "context_profile": scope.profile_payload(),
                "finder": {
                    "admitted": scope.lens_admitted,
                    "reason": scope.lens_refusal or "mounted",
                },
                "mounts": mounts.as_payload(),
                "limits": {
                    "max_question_chars": MAX_QUESTION_CHARS,
                    "searches_per_conversation": MAX_SEARCH_CALLS_PER_CONVERSATION,
                    "proposals_per_conversation": MAX_PROPOSALS_PER_CONVERSATION,
                    "citations_per_query": DEFAULT_CITATION_LIMIT,
                    "finder_entries": DEFAULT_ENTRY_LIMIT,
                    "followup_pages": MAX_FOLLOWUP_PAGES,
                    "max_previous_answer_chars": MAX_FOLLOWUP_ANSWER_CHARS,
                },
                "routes": {
                    "knowledge_page": "/knowledge?page=<page_id>",
                    "review_queue": "/knowledge?view=brain",
                },
            }
        )


class AssistantQueryView(AssistantAPIView):
    """A grounded read: accepted pages, their citations, and the receipt that proves it."""

    permission_classes = [IsAuthenticated, IsOrganizationMemberViewerWriteExempt]

    def post(self, request):
        serializer = QuerySerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"error": {"code": "invalid_request", "message": "invalid request", "fields": serializer.errors}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        body = serializer.validated_data
        conversation_id = body["conversation_id"]
        request_id = self.request_id(body.get("request_id", ""))
        scope: AssistantScope | None = None
        try:
            scope = self.scope(request)
            prior = find_by_request_id(scope=scope, request_id=request_id, kind="answer")
            if prior is not None:
                prior = _current_replay(scope, prior, body, request_id)
                return Response(
                    {"answer": _replayed_answer(prior), "receipt": prior, "replayed": True}
                )
            used = count_operations(
                scope=scope, conversation_id=conversation_id, kind=SEARCH_KINDS
            )
            allowance = search_allowance(limit=MAX_SEARCH_CALLS_PER_CONVERSATION, used=used)
            spent = search_allowance(limit=MAX_SEARCH_CALLS_PER_CONVERSATION, used=used + 1)
            started = stopwatch()
            answer = answer_question(
                scope=scope,
                question=body["question"],
                request_id=request_id,
                allowance=allowance,
                limit=int(body.get("limit") or DEFAULT_CITATION_LIMIT),
            )
        except KnowledgeServiceError as exc:
            _record_refusal(
                scope=scope,
                conversation_id=conversation_id,
                kind="answer",
                operation="search_accepted_pages",
                request_id=request_id,
                purpose=ASSISTANT_READ_PURPOSE,
                exc=exc,
            )
            return self.failure(exc)

        receipt = record_receipt(
            scope=scope,
            conversation_id=conversation_id,
            kind="answer",
            operation="search_accepted_pages",
            request_id=request_id,
            purpose=ASSISTANT_READ_PURPOSE,
            status="succeeded" if answer.status == "entry_points" else answer.status,
            question_hash=question_hash(body["question"]),
            served_page_ids=answer.page_ids,
            citations=[citation.as_payload() for citation in answer.citations],
            budget={"search": spent.as_payload()},
            consumption={
                "citations": len(answer.citations),
                "claims": len(answer.claim_ids),
                "scan_bounded": answer.scan_bounded,
            },
            proves=answer.proves,
            does_not_prove=answer.does_not_prove,
            latency_ms=answer.latency_ms or elapsed_ms(started),
            object_count=len(answer.citations),
        )
        payload = answer.as_payload()
        # The allowance the caller has AFTER this search, not before it: a response
        # that said "4 left" on the first of four would be wrong in the one place it
        # is read.
        payload["allowance"] = spent.as_payload()
        return Response(
            {
                "answer": payload,
                "receipt": receipt_payload(receipt),
            }
        )


class AssistantFinderView(AssistantAPIView):
    """One governed finder call: judged entry points, the citations they support, a receipt.

    This is the optional route. It is the source's ``find_in_brain`` tool with the
    tool half removed: the caller supplies a question, the lens decides whether
    native pages are searched at all, the finder verifies and judges, and every
    native page is read again by id before it is cited.

    The judge is the platform's. With no judgment key configured the finder still
    searches by words and the response says ``unjudged`` with the reason
    (``unconfigured``); a configured judge orders the same candidates and the
    response says ``judged``. Neither answer is silently promoted to the other.
    """

    permission_classes = [IsAuthenticated, IsOrganizationMemberViewerWriteExempt]

    def post(self, request):
        serializer = FinderSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"error": {"code": "invalid_request", "message": "invalid request", "fields": serializer.errors}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        body = serializer.validated_data
        conversation_id = body["conversation_id"]
        request_id = self.request_id(body.get("request_id", ""))
        scope: AssistantScope | None = None
        try:
            scope = self.scope(request)
            prior = find_by_request_id(scope=scope, request_id=request_id, kind="finder")
            if prior is not None:
                prior = _current_replay(scope, prior, body, request_id)
                return Response(
                    {"finder": _replayed_finder(prior), "receipt": prior, "replayed": True}
                )
            used = count_operations(
                scope=scope, conversation_id=conversation_id, kind=SEARCH_KINDS
            )
            allowance = search_allowance(limit=MAX_SEARCH_CALLS_PER_CONVERSATION, used=used)
            spent = search_allowance(limit=MAX_SEARCH_CALLS_PER_CONVERSATION, used=used + 1)
            started = stopwatch()
            reading = find_entries(
                scope=scope,
                question=body["question"],
                request_id=request_id,
                allowance=allowance,
                limit=int(body.get("limit") or DEFAULT_ENTRY_LIMIT),
            )
            # The allowance the caller has AFTER this call, for the same reason the
            # query route reports the post-call figure: it is read in the one place
            # a "searches left" count is visible.
            reading = _with_allowance(reading, spent)
        except KnowledgeServiceError as exc:
            _record_refusal(
                scope=scope,
                conversation_id=conversation_id,
                kind="finder",
                operation=FINDER_OPERATION,
                request_id=request_id,
                purpose=ASSISTANT_FINDER_PURPOSE,
                exc=exc,
            )
            return self.failure(exc)

        payload = reading.as_payload()
        receipt_status = _finder_receipt_status(reading)
        receipt = record_receipt(
            scope=scope,
            conversation_id=conversation_id,
            kind="finder",
            operation=FINDER_OPERATION,
            request_id=request_id,
            purpose=ASSISTANT_FINDER_PURPOSE,
            status=receipt_status,
            question_hash=question_hash(body["question"]),
            served_page_ids=[citation.page_id for citation in reading.citations],
            citations=[citation.as_payload() for citation in reading.citations],
            budget={"search": spent.as_payload()},
            consumption={
                "entries": len(reading.entries),
                "citations": len(reading.citations),
                "non_native_entry_points": sum(
                    1 for entry in reading.entries if entry.kind != "native"
                ),
                "unreadable_native_entries": sum(
                    1
                    for entry in reading.entries
                    if entry.kind == "native" and entry.citation is None
                ),
                "judge_status": reading.judge.get("status", ""),
                "judge_skip_reason": reading.judge.get("skip_reason", ""),
                "judge_candidates": reading.judge.get("candidates", 0),
                "recall_complete": reading.recall.get("complete", False),
                "recall_stopped": reading.recall.get("stopped", ""),
                "native_pages": reading.native_pages_refusal or "searched",
            },
            proves=reading.proves,
            does_not_prove=reading.does_not_prove,
            detail={
                "match": reading.match,
                "guidance": reading.guidance,
                "query_route": reading.query_route,
                "judge": dict(reading.judge),
                "recall": dict(reading.recall),
                # The entry points themselves, so a replay answers with the same
                # list a reader saw instead of a reconstruction of it.
                "entries": [entry.as_payload() for entry in reading.entries],
            },
            latency_ms=reading.latency_ms or elapsed_ms(started),
            object_count=len(reading.citations),
        )
        return Response(
            {
                "finder": payload,
                "receipt": receipt_payload(receipt),
            }
        )


def _assistant_page(page: dict[str, Any]) -> dict[str, Any]:
    """Discovery metadata and current facts, in the existing follow-up wire shape."""
    facts = current_claims(page)
    fact_ids = {fact.id for fact in facts}
    return {
        **{key: page[key] for key in ("id", "slug", "title", "page_type", "owner", "as_of") if page.get(key) is not None},
        "body": "\n".join(fact.text for fact in facts),
        "claims": [dict(claim) for claim in page.get("claims", ()) if claim.get("id") in fact_ids],
        "evidence_kind": "claim" if facts else "document",
    }


class AssistantFollowUpView(AssistantAPIView):
    """Re-read the cited page by id; answer a dispute or a provenance question from it."""

    permission_classes = [IsAuthenticated, IsOrganizationMemberViewerWriteExempt]

    def post(self, request):
        serializer = FollowUpSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"error": {"code": "invalid_request", "message": "invalid request", "fields": serializer.errors}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        body = serializer.validated_data
        conversation_id = body["conversation_id"]
        request_id = self.request_id(body.get("request_id", ""))
        try:
            scope = self.scope(request)
        except KnowledgeServiceError as exc:
            return self.failure(exc)

        started = stopwatch()
        requested: list[str] = []
        if body.get("page_id"):
            requested.append(str(body["page_id"]))
        for page in cited_pages(body.get("previous_answer", "")):
            if page.page_id and page.page_id not in requested:
                requested.append(page.page_id)
        requested = requested[:MAX_FOLLOWUP_PAGES]

        cache: dict[str, Any] = {}

        def read_page(page_id: str):
            if page_id in cache:
                return cache[page_id]
            try:
                page = page_for_citation(scope=scope, page_id=page_id, request_id=request_id)
            except KnowledgeServiceError:
                cache[page_id] = None
                return None
            cache[page_id] = _assistant_page(page)
            return cache[page_id]

        # Read the pages the caller named first. The reply builder uses the same
        # ``read_page`` and the same cache, so a page is read once per follow-up and
        # a follow-up that asks for no reply still returns the page it was given.
        for page_id in requested:
            read_page(page_id)

        kind, reply = answer_followup(
            user_text=body.get("message", ""),
            previous_answers=[body.get("previous_answer", "")],
            read_page=read_page,
        )
        pages = [page for page in (cache.get(page_id) for page_id in requested) if page]
        citations = [citation_for_page(page) for page in pages]
        status_value = ("succeeded" if any(c.facts for c in citations) else "entry_points" if pages else "empty")
        detail: dict[str, Any] = {}
        if kind:
            detail["followup"] = kind
        if not pages:
            detail["message"] = (
                "None of the cited pages could be read again for this reader. Nothing was "
                "retracted: a page that cannot be opened now is not evidence against it."
            )
        receipt = record_receipt(
            scope=scope,
            conversation_id=conversation_id,
            kind="followup",
            operation="read_accepted_page_by_id",
            request_id=request_id,
            purpose=ASSISTANT_FOLLOWUP_PURPOSE,
            status="succeeded" if status_value == "entry_points" else status_value,
            served_page_ids=[citation.page_id for citation in citations],
            citations=[citation.as_payload() for citation in citations],
            consumption={
                "requested_pages": len(requested),
                "pages_read": len(pages),
                "answered_followup": kind,
            },
            proves=(
                "each page was read again by id through the accepted-page door",
            ),
            does_not_prove=("a page that failed the door is quoted from nothing",),
            detail=detail,
            latency_ms=elapsed_ms(started),
            object_count=len(citations),
        )
        return Response(
            {
                "status": status_value,
                "followup": kind,
                "reply": reply,
                "citations": [citation.as_payload() for citation in citations],
                "pages": pages,
                "receipt": receipt_payload(receipt),
            }
        )


class AssistantProposalView(AssistantAPIView):
    """File shared knowledge for review. Never accept it."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def post(self, request):
        serializer = ProposalSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"error": {"code": "invalid_request", "message": "invalid request", "fields": serializer.errors}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        body = serializer.validated_data
        conversation_id = body["conversation_id"]
        request_id = self.request_id(body.get("request_id", ""))
        try:
            scope = self.scope(request)
        except KnowledgeServiceError as exc:
            return self.failure(exc)

        prior = find_by_request_id(scope=scope, request_id=request_id, kind="proposal")
        if prior is not None:
            return Response(
                {"proposal": _replayed_proposal(prior), "receipt": prior, "replayed": True},
                status=status.HTTP_201_CREATED,
            )
        started = stopwatch()
        used = count_operations(scope=scope, conversation_id=conversation_id, kind="proposal")
        try:
            proposal_input = clean_proposal(
                title=body["title"],
                statement=body["statement"],
                body=body.get("body", ""),
                page_type=body.get("page_type", ""),
                source_note=body.get("source_note", ""),
            )
            submitted = submit_proposal(
                scope=scope,
                proposal=proposal_input,
                request_id=request_id,
                proposals_used=used,
            )
        except KnowledgeServiceError as exc:
            _record_refusal(
                scope=scope,
                conversation_id=conversation_id,
                kind="proposal",
                operation="brain_review_propose_page",
                request_id=request_id,
                purpose=ASSISTANT_PROPOSAL_PURPOSE,
                exc=exc,
            )
            return self.failure(exc)

        # Read the proposal back through the accepted-page door. A fresh proposal
        # must not be readable as knowledge; this is the check that says so in data
        # rather than in a comment.
        activated_page = read_page_after_proposal(
            scope=scope, page_id=submitted.page_id, request_id=request_id
        )
        receipt = record_receipt(
            scope=scope,
            conversation_id=conversation_id,
            kind="proposal",
            operation="brain_review_propose_page",
            request_id=request_id,
            purpose=ASSISTANT_PROPOSAL_PURPOSE,
            status="succeeded",
            served_page_ids=[submitted.page_id],
            budget={
                "proposals": {
                    "limit": MAX_PROPOSALS_PER_CONVERSATION,
                    "used": used + 1,
                    "remaining": max(0, MAX_PROPOSALS_PER_CONVERSATION - used - 1),
                }
            },
            consumption={"readable_as_accepted": activated_page is not None},
            proves=(
                "the proposal was created with status proposed",
                "the proposal is not readable through the accepted-page door",
            ),
            does_not_prove=(
                "a reviewer has not seen it",
                "the claim is not knowledge until a person accepts it",
            ),
            detail={
                "page_type": submitted.page_type,
                "review_url": submitted.review_url,
                "slug": submitted.slug,
                "title": submitted.title,
            },
            latency_ms=elapsed_ms(started),
            object_count=1,
        )
        return Response(
            {
                "proposal": submitted.as_payload(),
                "readable_as_accepted": activated_page is not None,
                "receipt": receipt_payload(receipt),
            },
            status=status.HTTP_201_CREATED,
        )


class AssistantReceiptListView(AssistantAPIView):
    """A bounded page of this reader's receipts, newest first."""

    def get(self, request):
        serializer = ReceiptListSerializer(data=request.query_params)
        if not serializer.is_valid():
            return Response(
                {"error": {"code": "invalid_request", "message": "invalid request", "fields": serializer.errors}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            scope = self.scope(request)
            receipts = list_receipts(
                scope=scope,
                conversation_id=serializer.validated_data["conversation_id"],
                kind=serializer.validated_data["kind"],
                limit=serializer.validated_data["limit"],
                before=serializer.validated_data["before"],
            )
        except KnowledgeServiceError as exc:
            return self.failure(exc)
        return Response({"receipts": receipts, "count": len(receipts)})


class AssistantReceiptDetailView(AssistantAPIView):
    """One receipt of this tenant."""

    def get(self, request, receipt_id):
        try:
            scope = self.scope(request)
            return Response(read_receipt(scope=scope, receipt_id=receipt_id))
        except KnowledgeServiceError as exc:
            return self.failure(exc)


def _record_refusal(
    *,
    scope: AssistantScope | None,
    conversation_id: str,
    kind: str,
    operation: str,
    request_id: str,
    purpose: str,
    exc: Exception,
) -> None:
    """Record a refusal so the turn leaves evidence, and spend no allowance.

    The receipt's status is ``denied``, and the budget count excludes ``denied``
    rows: a refusal is worth auditing and is not worth a search. A failure while
    recording is swallowed on purpose — the caller is already returning the refusal,
    and turning it into a 500 would lose the message the operator needs.
    """

    if scope is None:
        return
    try:
        record_receipt(
            scope=scope,
            conversation_id=conversation_id,
            kind=kind,
            operation=operation,
            request_id=request_id,
            purpose=purpose,
            status="denied",
            detail={"code": getattr(exc, "code", ""), "message": str(exc)},
        )
    except Exception:  # noqa: BLE001 - evidence must never replace the refusal
        return


def _current_replay(scope: AssistantScope, receipt: dict[str, Any], body: dict[str, Any], request_id: str) -> dict[str, Any]:
    """Refresh prior addresses without a second search, judge call or budget charge."""
    from organization_knowledge.wiki_catalog_pages import read_page as read_catalog_page

    if (receipt["actor_id"] != scope.actor_id
            or receipt["conversation_id"] != body["conversation_id"]
            or receipt["question_hash"] != question_hash(body["question"])):
        raise KnowledgeServiceError("That request ID belongs to another read.")

    current = {}
    for page_id in receipt.get("served_page_ids") or ():
        if receipt["kind"] == "finder" and not scope.lens_admitted:
            continue
        try:
            page = page_for_citation(scope=scope, page_id=page_id, request_id=request_id)
        except (KnowledgeNotFound, KnowledgeAuthorizationError):
            continue
        current[page_id] = citation_for_page(page).as_payload()

    detail = dict(receipt.get("detail") or {})
    entries = []
    if receipt["kind"] == "finder":
        context = scope.context(purpose=ASSISTANT_FINDER_PURPOSE, request_id=request_id)
        for stored in detail.get("entries") or ():
            key = stored["subject_key"]
            if stored["kind"] == "native":
                citation = current.get(key.removeprefix("brain:"))
                if not citation:
                    continue
                title, snippet = citation["title"], citation["snippet"]
            else:
                try:
                    result = read_catalog_page(context, key)
                except (KnowledgeNotFound, KnowledgeAuthorizationError):
                    continue
                if result.status != "readable":
                    continue
                citation = None
                title, snippet = result.entry.title, result.entry.excerpt or ""
            entries.append({
                **stored, "title": title, "citation": citation, "why_snippet": snippet,
                "distilled_answer": snippet if citation else "", "connected_facts": [],
                "conflicts": [], "canonical_question": "", "agent_rule": "",
                "provenance": None,
            })
        detail["entries"] = entries
        if not entries:
            detail.update(match="none", guidance="No previously returned entries are readable.")

    citations = list(current.values())
    has_facts = any(row["facts"] for row in citations)
    status = "grounded" if has_facts else "entry_points" if citations or entries else "empty"
    return {
        **receipt, "recorded_status": receipt["status"], "view": "current_evidence",
        "status": status, "citations": citations, "served_page_ids": list(current),
        "object_count": len(citations), "detail": detail,
        "proves": ["Replayed evidence was re-read with the current caller's access."],
    }


def _replayed_answer(receipt: dict[str, Any]) -> dict[str, Any]:
    """The answer a stored receipt already recorded, in the answer payload's shape."""

    citations = list(receipt.get("citations") or [])
    return {
        "status": receipt.get("status"),
        "citations": citations,
        "citation_lines": [
            str(citation["citation"]) for citation in citations if citation.get("facts")
        ],
        "empty_content": ("Matching documents have no current sourced claims."
                          if receipt.get("status") == "entry_points"
                          else "" if citations else "Not recorded in the Company Brain."),
        "scan_bounded": bool((receipt.get("consumption") or {}).get("scan_bounded", False)),
        "lens_refusal": None,
        "latency_ms": receipt.get("latency_ms", 0),
        "allowance": (receipt.get("budget") or {}).get("search"),
        "proves": list(receipt.get("proves") or []),
        "does_not_prove": list(receipt.get("does_not_prove") or []),
        "replayed": True,
    }


def _with_allowance(reading: FinderReading, spent) -> FinderReading:
    """The same reading, reporting the allowance the caller has after the call."""

    return FinderReading(
        status=reading.status,
        match=reading.match,
        entries=reading.entries,
        citations=reading.citations,
        judge=reading.judge,
        recall=reading.recall,
        guidance=reading.guidance,
        native_pages_refusal=reading.native_pages_refusal,
        query_route=reading.query_route,
        broad_summary=reading.broad_summary,
        latency_ms=reading.latency_ms,
        allowance=spent,
        proves=reading.proves,
        does_not_prove=reading.does_not_prove,
    )


def _finder_receipt_status(reading: FinderReading) -> str:
    """The receipt status a finder reading earns.

    A recall that stopped on its own time or read bound is ``truncated`` whether or
    not it found something: the receipt must not claim a complete read. An
    unjudged answer that still found pages is ``succeeded`` with the skip reason in
    ``consumption`` and ``detail``; only a complete read that found nothing is
    ``empty``.
    """

    if reading.stopped in {"time_budget", "bounded_read"}:
        return "truncated"
    if reading.entries:
        return "succeeded"
    return "empty"


def _replayed_finder(receipt: dict[str, Any]) -> dict[str, Any]:
    """The finder reading a stored receipt already recorded."""

    detail = receipt.get("detail") or {}
    consumption = receipt.get("consumption") or {}
    citations = list(receipt.get("citations") or [])
    judge = dict(detail.get("judge") or {})
    recall = dict(detail.get("recall") or {})
    entries = list(detail.get("entries") or [])
    native = str(consumption.get("native_pages") or "")
    return {
        "status": (
            "grounded"
            if any(c.get("facts") for c in citations)
            else "entry_points"
            if entries
            else "empty"
        ),
        "match": str(detail.get("match") or ""),
        "citations": citations,
        "citation_lines": [
            str(citation["citation"]) for citation in citations if citation.get("facts")
        ],
        "entries": entries,
        "judge": judge,
        "recall": recall,
        "guidance": str(detail.get("guidance") or ""),
        "native_pages": "" if native in {"", "searched"} else native,
        "query_route": str(detail.get("query_route") or ""),
        "broad_summary": None,
        "latency_ms": receipt.get("latency_ms", 0),
        "allowance": (receipt.get("budget") or {}).get("search"),
        "proves": list(receipt.get("proves") or []),
        "does_not_prove": list(receipt.get("does_not_prove") or []),
        "replayed": True,
    }


def _replayed_proposal(receipt: dict[str, Any]) -> dict[str, Any]:
    """The proposal a stored receipt already filed, rebuilt from the receipt alone."""

    detail = receipt.get("detail") or {}
    page_ids = list(receipt.get("served_page_ids") or [])
    return {
        "status": "proposed",
        "activates_knowledge": False,
        "page_id": page_ids[0] if page_ids else "",
        "slug": detail.get("slug", ""),
        "page_type": detail.get("page_type", ""),
        "title": detail.get("title", ""),
        "review_url": detail.get("review_url", ""),
        "next_step": "Queued in Company Brain > Review for administrator acceptance.",
        "replayed": True,
    }


def _flag(request, name: str) -> bool:
    """A surface's own declaration, read loosely because it grants nothing."""

    value = request.query_params.get(name)
    if value is None:
        value = request.data.get(name) if hasattr(request, "data") else None
    if value is None:
        return True
    return str(value).strip().lower() not in {"0", "false", "no", ""}


__all__ = [
    "AssistantFinderView",
    "AssistantFollowUpView",
    "AssistantProposalView",
    "AssistantQueryView",
    "AssistantReceiptDetailView",
    "AssistantReceiptListView",
    "AssistantScopeView",
]
