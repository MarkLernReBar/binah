"""The trainer HTTP surface.

Ported from ``backend/trainer/views.py``. Mounted by the parent urls module at
``/api/v1/trainer/`` (see :mod:`trainer.urls`); this module never assumes its own
prefix, which is why every path here is relative.

EVERY VIEW IS ORG-SCOPED TWICE, ON PURPOSE
------------------------------------------
``IsOrganizationMember`` answers "may this actor act for an organization at all",
from ``Membership`` — an actor with no active membership row resolves no role and
is refused 403. Then every query filters ``organization=request.user.profile.organization``
and every object lookup carries it, so a foreign-organization id is a 404, not a
403. The two answers are deliberately different: 403 says "not your tenant's
business", 404 says "no such object for you", and a member of another tenant must
not be able to tell which ids exist.

WRITES ARE CSRF-PROTECTED BY THE SESSION AUTHENTICATION THE PARENT SETS UP.
``REST_FRAMEWORK.DEFAULT_AUTHENTICATION_CLASSES`` is SessionAuthentication, which
enforces Django's CSRF check on unsafe methods. No view opts out.

WHAT THIS SURFACE ADDS OVER THE SOURCE, AND WHY
-----------------------------------------------
``GET sessions/`` (the actor's sessions)
    Upstream has no session-discovery endpoint: the source's screen only showed
    recenter runs and the audit trail, and pair comparison had no entrypoint at
    all. A standalone trainer screen cannot reach a comparison without a session
    id, so this lists the actor's own sessions. For an ADMINISTRATOR it lists the
    organization's sessions instead — otherwise an admin who assigned a session
    to colleagues could not find the session they created, and the whole
    authoring workflow this slice adds would be unreachable from its own screen.

``POST sessions/create/``, ``POST sessions/<id>/comparisons/``,
``POST sessions/<id>/prescreen/``, ``POST sessions/<id>/approve/``
    Session creation, pair assignment and the pre-screen existed only as Python
    helpers, and the pre-screen judge had no provider at all: a standalone
    workspace could not produce a single decidable pair. These four routes are
    the smallest complete authoring path, and every one of them is
    administrator-only (``IsOrganizationAdmin``).

WHO MAY DO WHAT, AND WHERE THE LINE IS
--------------------------------------
* **authoring** (create a session, import pairs, run the pre-screen, approve)
  is an administrator of THIS organization. Approval is what unlocks decisions,
  so it is not something a member can grant themselves.
* **deciding** a pair is an active member's — ``IsOrganizationMember``, which
  already refuses a viewer's writes, plus the object lookup, which only ever
  finds a comparison assigned to the actor.
* **applying** and **reviewing** are administrators'.
* **No client contributes a verdict.** A request carrying ``overall_score``,
  ``scores``, ``judge_prescreen``, ``prescreen_status``, ``choice`` or an
  approval field is refused with ``client_supplied_verdict`` and the offending
  paths, before validation. Dropping those fields silently would leave an
  administrator believing they had set a score.

``context_profile_name`` on the session detail
    The source's detail response named the profile only by id. The screen has to
    print a name, and making the client resolve it would mean a second request
    against a route this slice does not own.
"""

from __future__ import annotations

from typing import Any

from django.db import models, transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from context_profiles.models import ContextProfile
from learning_support.personalization_judge import workspace_judge_status
from users.access_roles import normalize_platform_role, resolve_actor_platform_role
from users.permissions import IsOrganizationAdmin, IsOrganizationMember

from .apply import (
    apply_learned_preferences_to_context_profile,
    build_applied_weights_review,
    record_applied_weights_review,
)
from .audit import build_calibration_history
from .ingestion import ingest_trainer_comparison_edit
from .models import TrainerComparison, TrainerSession
from .operator_visibility import (
    build_preference_apply_audit_trail,
    build_recenter_runs,
    clamp_limit,
)
from .prescreen import (
    run_session_prescreen,
    session_can_reach_ready,
    session_prescreen_summary,
)
from .recenter import create_recentering_session
from .serializers import (
    RecenterRunSerializer,
    TrainerAuditEventSerializer,
    TrainerComparisonImportSerializer,
    TrainerSessionCreateSerializer,
    find_client_verdict_fields,
)
from .services import (
    PAIR_AUTHORING_STATUSES,
    PairImportRefused,
    approve_session_for_client_review,
    create_trainer_session,
    import_session_comparisons,
    try_mark_session_ready,
)

#: Roles that may author a session. Derived from ``users.access_roles``, which is
#: the only authority; this set is never compared against ``UserProfile.role``.
_AUTHORING_ROLES = frozenset({"admin", "superadmin"})


def _organization(request):
    return request.user.profile.organization


def _actor_role(request) -> str | None:
    return normalize_platform_role(
        resolve_actor_platform_role(actor=request.user, organization=_organization(request))
    )


def _is_admin(request) -> bool:
    return _actor_role(request) in _AUTHORING_ROLES


def _capabilities(request) -> dict[str, Any]:
    """What this actor may do HERE, so the screen renders buttons it can use.

    Advisory for the UI and nothing more: every one of these decisions is
    enforced again by the view's permission class and by the org-scoped lookup.
    """

    role = _actor_role(request)
    admin = role in _AUTHORING_ROLES
    return {
        "role": role or "",
        "can_author": admin,
        "can_prescreen": admin,
        "can_approve": admin,
        "can_decide": bool(role) and role != "viewer",
        "can_apply": admin,
        "can_review": admin,
    }


def _refuse_client_verdict(request) -> Response | None:
    """400 when the body carries a decision the server owns, naming each path."""

    fields = find_client_verdict_fields(request.data)
    if not fields:
        return None
    return Response(
        {
            "error": "client_supplied_verdict",
            "fields": fields,
            "detail": "Scores, prescreen status, choices and approval are server-side decisions.",
        },
        status=status.HTTP_400_BAD_REQUEST,
    )


def _serialize_comparison(comparison: TrainerComparison) -> dict:
    return {
        "id": str(comparison.id),
        "contact_ref": comparison.contact_ref,
        "candidate_a": comparison.candidate_a,
        "candidate_b": comparison.candidate_b,
        "presentation_order_swapped": comparison.presentation_order_swapped,
        "choice": comparison.choice,
        "edit_text": comparison.edit_text,
        "prescreen_status": comparison.prescreen_status,
    }


def _judge_overall(comparison: TrainerComparison, side: str) -> int | None:
    payload = comparison.judge_prescreen if isinstance(comparison.judge_prescreen, dict) else {}
    entry = payload.get(side)
    if isinstance(entry, dict):
        value = entry.get("overall_score")
        if isinstance(value, int):
            return value
    return None


def _admin_pair_row(comparison: TrainerComparison) -> dict[str, Any]:
    """One pair as the authoring administrator sees it: who, what state, what score."""

    return {
        "id": str(comparison.id),
        "assigned_to": getattr(comparison.assigned_to, "email", "") or "",
        "prescreen_status": comparison.prescreen_status,
        "choice": comparison.choice,
        "score_a": _judge_overall(comparison, "candidate_a"),
        "score_b": _judge_overall(comparison, "candidate_b"),
        "judge_refusal": (
            str((comparison.judge_prescreen or {}).get("error") or "")
            if isinstance(comparison.judge_prescreen, dict)
            and (comparison.judge_prescreen or {}).get("judge_unavailable")
            else ""
        ),
        "created_at": comparison.created_at.isoformat(),
        "completed_at": (
            comparison.completed_at.isoformat() if comparison.completed_at else None
        ),
    }


def _session_workflow_payload(
    session: TrainerSession, request, *, pairs: list[dict] | None = None
) -> dict[str, Any]:
    """The authoring readback: state, gate, provider status and every pair.

    One shape for create, import, prescreen and approve, so the screen can apply
    the response of any of them to the same view model.
    """

    prescreen = session_prescreen_summary(session)
    ready, _summary = session_can_reach_ready(session)
    if pairs is None:
        comparisons = (
            session.comparisons.select_related("assigned_to").order_by("created_at")
        )
        pairs = [_admin_pair_row(comparison) for comparison in comparisons]
    approver = getattr(session, "operator_approved_by", None)
    return {
        "id": str(session.id),
        "status": session.status,
        "purpose": session.purpose,
        "context_profile_id": str(session.context_profile_id),
        "context_profile_name": session.context_profile.name,
        "context_profile_slug": session.context_profile.slug,
        "operator_approved": session.operator_approved_at is not None,
        "operator_approved_at": (
            session.operator_approved_at.isoformat() if session.operator_approved_at else None
        ),
        "operator_approved_by": getattr(approver, "email", "") or "",
        "prescreen_summary": prescreen,
        "prescreen_floor_score": session.prescreen_floor_score,
        "target_comparisons_per_user": session.target_comparisons_per_user,
        "weighting_variants": session.weighting_variants or [],
        "ready_for_decisions": ready,
        "judge": workspace_judge_status(session.organization),
        "pairs": pairs,
        "created_at": session.created_at.isoformat(),
    }


def _parse_limit(request) -> tuple[int | None, Response | None]:
    raw = request.query_params.get("limit")
    if raw in (None, ""):
        return None, None
    try:
        return int(raw), None
    except (TypeError, ValueError):
        return None, Response(
            {"error": "limit must be an integer"},
            status=status.HTTP_400_BAD_REQUEST,
        )


class TrainerRecenterRunsView(APIView):
    """Read-only operator listing of scheduled + manual recenter activity."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request):
        organization = _organization(request)
        limit, error = _parse_limit(request)
        if error is not None:
            return error
        runs = build_recenter_runs(organization=organization, limit=clamp_limit(limit))
        data = RecenterRunSerializer(runs, many=True).data
        return Response({"runs": data, "count": len(data)})


class TrainerAuditTrailView(APIView):
    """Read-only operator listing of org-wide trainer audit events, newest first."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request):
        organization = _organization(request)
        limit, error = _parse_limit(request)
        if error is not None:
            return error
        events = build_preference_apply_audit_trail(
            organization=organization,
            limit=clamp_limit(limit),
        )
        data = TrainerAuditEventSerializer(events, many=True).data
        return Response({"events": data, "count": len(data)})


class TrainerCalibrationHistoryView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request):
        organization = _organization(request)
        limit = int(request.query_params.get("limit") or 25)
        return Response(build_calibration_history(organization=organization, limit=limit))


class TrainerSessionListView(APIView):
    """Sessions this actor can work on: their own, or the organization's if admin.

    Read-only discovery (see module docstring). An administrator's scope is the
    whole organization because authoring is their job: the session they created
    and assigned to five colleagues is not one of "their" sessions by the
    comparison assignment rule, and hiding it left the workflow with no entry.
    """

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request):
        organization = _organization(request)
        admin = _is_admin(request)
        if admin:
            sessions = (
                TrainerSession.objects.filter(organization=organization)
                .select_related("context_profile")
                .annotate(
                    row_total=models.Count("comparisons"),
                    row_completed=models.Count(
                        "comparisons", filter=models.Q(comparisons__choice__isnull=False)
                    ),
                    row_passed=models.Count(
                        "comparisons",
                        filter=models.Q(
                            comparisons__prescreen_status=TrainerComparison.PrescreenStatus.PASSED
                        ),
                    ),
                )
                .order_by("-created_at")
            )
        else:
            # The filter keeps every counter to THIS actor's own comparisons, so
            # one person's progress never reads as another's.
            mine = models.Q(comparisons__assigned_to=request.user)
            sessions = (
                TrainerSession.objects.filter(
                    organization=organization, comparisons__assigned_to=request.user
                )
                .select_related("context_profile")
                .annotate(
                    row_total=models.Count("comparisons", filter=mine),
                    row_completed=models.Count(
                        "comparisons",
                        filter=mine & models.Q(comparisons__choice__isnull=False),
                    ),
                    row_pending=models.Count(
                        "comparisons",
                        filter=mine & models.Q(comparisons__choice__isnull=True),
                    ),
                    row_passed=models.Count(
                        "comparisons",
                        filter=mine
                        & models.Q(
                            comparisons__prescreen_status=TrainerComparison.PrescreenStatus.PASSED
                        ),
                    ),
                )
                .distinct()
                .order_by("-created_at")
            )

        rows = [
            {
                "id": str(session.id),
                "status": session.status,
                "purpose": session.purpose,
                "context_profile_id": str(session.context_profile_id),
                "context_profile_name": session.context_profile.name,
                "operator_approved": session.operator_approved_at is not None,
                "comparisons_total": session.row_total,
                "comparisons_completed": session.row_completed,
                "comparisons_pending": session.row_total - session.row_completed,
                "comparisons_passed": session.row_passed,
                "prescreen_target": session.target_comparisons_per_user,
                "created_at": session.created_at.isoformat(),
            }
            for session in sessions
        ]
        return Response(
            {
                "sessions": rows,
                "count": len(rows),
                # Provider state rides on the list so an administrator learns
                # whether anything can be scored BEFORE authoring a session: a
                # screen that only said so after a failed pre-screen would send
                # them looking for the wrong problem.
                "judge": workspace_judge_status(organization),
                "scope": "organization" if admin else "assigned",
                "capabilities": _capabilities(request),
            }
        )


class TrainerSessionCreateView(APIView):
    """Create a calibration session against one of this organization's profiles."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request):
        refusal = _refuse_client_verdict(request)
        if refusal is not None:
            return refusal
        serializer = TrainerSessionCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        organization = _organization(request)
        profile = ContextProfile.all_objects.filter(
            organization=organization,
            id=serializer.validated_data["context_profile_id"],
        ).first()
        if profile is None:
            # 404 for the same reason every other foreign id is: a profile that
            # belongs to another workspace must not be distinguishable from one
            # that does not exist.
            return Response(
                {"error": "context_profile_not_found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        session = create_trainer_session(
            organization=organization,
            context_profile=profile,
            created_by=request.user,
            purpose=serializer.validated_data["purpose"],
            weighting_variants=serializer.validated_data.get("weighting_variants") or None,
            target_comparisons_per_user=serializer.validated_data["target_comparisons_per_user"],
            prescreen_floor_score=serializer.validated_data["prescreen_floor_score"],
        )
        return Response(
            _session_workflow_payload(session, request, pairs=[]),
            status=status.HTTP_201_CREATED,
        )


class TrainerComparisonImportView(APIView):
    """Import authentic pairs and assign them to members of this organization."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request, session_id):
        refusal = _refuse_client_verdict(request)
        if refusal is not None:
            return refusal
        session = get_object_or_404(
            TrainerSession, id=session_id, organization=_organization(request)
        )
        serializer = TrainerComparisonImportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            created = import_session_comparisons(
                session=session,
                rows=serializer.validated_data["comparisons"],
                fallback_assignee=request.user,
            )
        except PairImportRefused as refused:
            code = (
                status.HTTP_409_CONFLICT
                if refused.reason in {"session_not_authoring_pairs"}
                else status.HTTP_400_BAD_REQUEST
            )
            return Response({"error": refused.reason, **refused.as_dict()}, status=code)
        payload = _session_workflow_payload(session, request)
        payload["imported_count"] = len(created)
        payload["imported_ids"] = [str(comparison.id) for comparison in created]
        return Response(payload, status=status.HTTP_201_CREATED)


class TrainerSessionPrescreenView(APIView):
    """Run the source pre-screen rubric with THIS workspace's configured model.

    No score is accepted from the caller and none is invented here: the pair is
    scored by the judge port, and a workspace with no usable provider is refused
    with the reason rather than scored at zero.
    """

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request, session_id):
        refusal = _refuse_client_verdict(request)
        if refusal is not None:
            return refusal
        session = get_object_or_404(
            TrainerSession, id=session_id, organization=_organization(request)
        )
        if session.status not in PAIR_AUTHORING_STATUSES:
            return Response(
                {
                    "error": "session_not_prescreenable",
                    "status": session.status,
                    "detail": "Pre-screening runs before a session is ready.",
                },
                status=status.HTTP_409_CONFLICT,
            )
        if not session.comparisons.exists():
            return Response(
                {"error": "no_comparisons"},
                status=status.HTTP_409_CONFLICT,
            )

        judge = workspace_judge_status(session.organization)
        if not judge["available"]:
            return Response(
                {
                    "error": "judge_unavailable",
                    "judge": judge,
                    "prescreen_summary": session_prescreen_summary(session),
                },
                status=status.HTTP_409_CONFLICT,
            )

        summary = run_session_prescreen(session)
        if summary.get("judge_unavailable"):
            return Response(
                {
                    "error": "judge_unavailable",
                    "detail": summary.get("judge_refusal") or "",
                    "judge": judge,
                    "prescreen_summary": summary,
                    "pairs": [
                        _admin_pair_row(comparison)
                        for comparison in session.comparisons.select_related("assigned_to")
                    ],
                },
                status=status.HTTP_409_CONFLICT,
            )

        # Approval may already be recorded (it is often given before scoring), so
        # the READY promotion belongs here too. ``try_mark_session_ready`` is
        # idempotent and only moves a session forward.
        try_mark_session_ready(session)
        session.refresh_from_db()
        payload = _session_workflow_payload(session, request)
        payload["prescreen_summary"] = summary
        return Response(payload)


class TrainerSessionApproveView(APIView):
    """The operator's explicit sign-off, which is what unlocks member decisions."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request, session_id):
        refusal = _refuse_client_verdict(request)
        if refusal is not None:
            return refusal
        session = get_object_or_404(
            TrainerSession, id=session_id, organization=_organization(request)
        )
        if session.status in {
            TrainerSession.Status.APPLIED,
            TrainerSession.Status.DISCARDED,
        }:
            return Response(
                {"error": "session_not_approvable", "status": session.status},
                status=status.HTTP_409_CONFLICT,
            )
        approve_session_for_client_review(session=session, approved_by=request.user)
        ready, _summary = try_mark_session_ready(session)
        session.refresh_from_db()
        payload = _session_workflow_payload(session, request)
        payload["ready_for_decisions"] = ready
        return Response(payload)


class TrainerSessionDetailView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get(self, request, session_id):
        organization = _organization(request)
        session = get_object_or_404(TrainerSession, id=session_id, organization=organization)
        comparisons = session.comparisons.filter(assigned_to=request.user).order_by("created_at")
        pending = comparisons.filter(choice__isnull=True)
        next_comparison = pending.filter(
            prescreen_status=TrainerComparison.PrescreenStatus.PASSED
        ).first()
        prescreen = session_prescreen_summary(session)
        payload: dict[str, Any] = {
            "id": str(session.id),
            "status": session.status,
            "purpose": session.purpose,
            "context_profile_id": str(session.context_profile_id),
            "context_profile_name": session.context_profile.name,
            "operator_approved": prescreen["operator_approved"],
            "prescreen_summary": prescreen,
            "comparisons_total": comparisons.count(),
            "comparisons_completed": comparisons.exclude(choice__isnull=True).count(),
            "comparisons_pending": pending.count(),
            "next_comparison": (
                _serialize_comparison(next_comparison) if next_comparison else None
            ),
            "applied_weights_review": build_applied_weights_review(session),
            "capabilities": _capabilities(request),
        }
        if _is_admin(request):
            # The authoring block is administrator-only: a member needs the pair
            # they were assigned, not who else was assigned what, and provider
            # configuration is an administrative concern.
            workflow = _session_workflow_payload(session, request)
            payload.update(
                {
                    "operator_approved_at": workflow["operator_approved_at"],
                    "operator_approved_by": workflow["operator_approved_by"],
                    "prescreen_floor_score": workflow["prescreen_floor_score"],
                    "target_comparisons_per_user": workflow[
                        "target_comparisons_per_user"
                    ],
                    "weighting_variants": workflow["weighting_variants"],
                    "ready_for_decisions": workflow["ready_for_decisions"],
                    "judge": workflow["judge"],
                    "pairs": workflow["pairs"],
                }
            )
        return Response(payload)


class TrainerComparisonPickView(APIView):
    """Record one A/B decision, feed it to learning, and apply when the last lands."""

    permission_classes = [IsAuthenticated, IsOrganizationMember]

    @transaction.atomic
    def post(self, request, session_id, comparison_id):
        organization = _organization(request)
        session = get_object_or_404(TrainerSession.objects.select_for_update(), id=session_id, organization=organization)
        comparison = get_object_or_404(
            TrainerComparison,
            id=comparison_id,
            session=session,
            organization=organization,
            assigned_to=request.user,
        )
        choice = str(request.data.get("choice") or "").strip().lower()
        allowed = {
            TrainerComparison.Choice.A,
            TrainerComparison.Choice.B,
            TrainerComparison.Choice.NEITHER,
        }
        if choice not in allowed:
            return Response(
                {"error": "choice must be one of: a, b, neither"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Two 409s, in this order, because they need different remedies: the first
        # is an operator approval that is missing, the second is a pre-screen that
        # has not cleared this pair yet.
        if session.operator_approved_at is None:
            return Response(
                {"error": "trainer_session_not_operator_approved"},
                status=status.HTTP_409_CONFLICT,
            )
        if comparison.prescreen_status != TrainerComparison.PrescreenStatus.PASSED:
            return Response(
                {
                    "error": "comparison_prescreen_not_passed",
                    "prescreen_status": comparison.prescreen_status,
                },
                status=status.HTTP_409_CONFLICT,
            )

        edit_text = str(request.data.get("edit_text") or "").strip()
        if comparison.completed_at is not None:
            if comparison.choice != choice or comparison.edit_text != edit_text:
                return Response({"error": "comparison_already_decided"}, status=status.HTTP_409_CONFLICT)
        else:
            comparison.choice = choice
            comparison.edit_text = edit_text
            comparison.completed_at = timezone.now()
            comparison.save(update_fields=["choice", "edit_text", "completed_at", "updated_at"])

        if session.status == TrainerSession.Status.READY:
            session.status = TrainerSession.Status.IN_PROGRESS
            session.save(update_fields=["status", "updated_at"])

        ingestion = ingest_trainer_comparison_edit(comparison=comparison)

        remaining = session.comparisons.filter(
            assigned_to=request.user,
            choice__isnull=True,
        ).count()
        apply_result: dict | None = None
        # Applies when the WHOLE session is decided, not just this actor's share:
        # one operator finishing their queue must not publish a half-decided
        # session's tally.
        if session.status != TrainerSession.Status.APPLIED and not session.comparisons.filter(choice__isnull=True).exists():
            apply_result = apply_learned_preferences_to_context_profile(
                session=session,
                applied_by=request.user,
            )

        return Response(
            {
                "comparison": _serialize_comparison(comparison),
                "comparisons_pending": remaining,
                "session_status": session.status,
                "ingestion": ingestion,
                "apply": apply_result,
            }
        )


class TrainerSessionApplyView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request, session_id):
        refusal = _refuse_client_verdict(request)
        if refusal is not None:
            return refusal
        organization = _organization(request)
        session = get_object_or_404(TrainerSession, id=session_id, organization=organization)
        result = apply_learned_preferences_to_context_profile(
            session=session,
            applied_by=request.user,
        )
        if not result.get("applied"):
            return Response(result, status=status.HTTP_409_CONFLICT)
        return Response(result)


class TrainerSessionRecenterView(APIView):
    """Starting the next round creates a session, so it is authoring: admin only."""

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request, session_id):
        organization = _organization(request)
        session = get_object_or_404(TrainerSession, id=session_id, organization=organization)
        new_session, result = create_recentering_session(
            source_session=session,
            created_by=request.user,
        )
        if not result.get("created"):
            return Response(result, status=status.HTTP_409_CONFLICT)
        result["applied_weights_review"] = build_applied_weights_review(session)
        result["recenter_session_id"] = str(new_session.id)
        return Response(result, status=status.HTTP_201_CREATED)


class TrainerSessionReviewView(APIView):
    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    def post(self, request, session_id):
        organization = _organization(request)
        session = get_object_or_404(TrainerSession, id=session_id, organization=organization)
        result = record_applied_weights_review(
            session=session,
            reviewer=request.user,
            decision=str(request.data.get("decision") or ""),
            note=str(request.data.get("note") or ""),
        )
        if not result.get("recorded"):
            return Response(result, status=status.HTTP_409_CONFLICT)
        return Response(result)
