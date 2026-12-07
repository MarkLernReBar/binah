"""Org-scoped scheduled trainer re-centering.

Ported from ``backend/trainer/scheduled_recenter.py``. Four skip reasons, in the
source's order, and the order is the operator's diagnosis ladder:

``no_trainer_calibration``
    nothing has ever been applied to this profile;
``review_not_accepted``
    something was applied but an admin rejected it — re-centering off a rejected
    calibration would train the next round on a decision that was overruled;
``recent_recentering_exists``
    a re-centering session was already created inside the window;
``no_applied_session``
    calibration metadata exists but no APPLIED session backs it (a hand-edited
    profile, or an evicted history).

Each skip is reported per profile, so a silent no-op day is visible in the task
result rather than being indistinguishable from "nothing was due".
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.db import transaction
from django.utils import timezone

from context_profiles.models import ContextProfile
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.rls import tenant_database_unit_if_unbound

from .audit import append_trainer_audit_event
from .models import TrainerSession
from .recenter import create_recentering_session

DEFAULT_RECENTER_INTERVAL_DAYS = 30

#: Review statuses a scheduled re-centering may proceed from. ``pending_admin_review``
#: is admitted on purpose: the source re-centers on cadence while a review is
#: outstanding, and blocking on it would let an unreviewed profile silently stop
#: learning. ``rejected_by_admin`` is NOT admitted.
QUALIFYING_REVIEW_STATUSES = {"accepted_by_admin", "pending_admin_review"}


def _latest_applied_session(
    *, organization, context_profile: ContextProfile
) -> TrainerSession | None:
    return (
        TrainerSession.objects.filter(
            organization=organization,
            context_profile=context_profile,
            status=TrainerSession.Status.APPLIED,
        )
        .order_by("-applied_at")
        .first()
    )


def _recent_recentering_exists(
    *,
    organization,
    context_profile: ContextProfile,
    since,
) -> bool:
    return TrainerSession.objects.filter(
        organization=organization,
        context_profile=context_profile,
        purpose=TrainerSession.Purpose.RECENTERING,
        created_at__gte=since,
    ).exists()


def run_scheduled_recentering_for_organization(
    *,
    organization,
    interval_days: int = DEFAULT_RECENTER_INTERVAL_DAYS,
) -> dict[str, Any]:
    """Create re-centering sessions for calibrated profiles that are due.

    In-body atomic, not a decorator (source contract 12).
    """

    using = current_tenant_db_alias()
    with tenant_database_unit_if_unbound(organization.pk, using=using), transaction.atomic(using=using):
        since = timezone.now() - timedelta(days=max(1, int(interval_days)))
        created: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        profiles = ContextProfile.objects.filter(organization=organization, is_active=True)
        for profile in profiles:
            overrides = dict(profile.source_overrides or {})
            calibration = dict(overrides.get("trainer_calibration") or {})
            if not calibration.get("session_id"):
                skipped.append(
                    {
                        "context_profile_id": str(profile.id),
                        "reason": "no_trainer_calibration",
                    }
                )
                continue

            review_status = str(overrides.get("trainer_review_status") or "")
            if review_status not in QUALIFYING_REVIEW_STATUSES:
                skipped.append(
                    {
                        "context_profile_id": str(profile.id),
                        "reason": "review_not_accepted",
                        "review_status": review_status,
                    }
                )
                continue

            if _recent_recentering_exists(
                organization=organization,
                context_profile=profile,
                since=since,
            ):
                skipped.append(
                    {
                        "context_profile_id": str(profile.id),
                        "reason": "recent_recentering_exists",
                    }
                )
                continue

            source_session = _latest_applied_session(
                organization=organization,
                context_profile=profile,
            )
            if source_session is None:
                skipped.append(
                    {
                        "context_profile_id": str(profile.id),
                        "reason": "no_applied_session",
                    }
                )
                continue

            new_session, result = create_recentering_session(
                source_session=source_session,
                created_by=None,
            )
            if not result.get("created"):
                skipped.append(
                    {
                        "context_profile_id": str(profile.id),
                        "reason": result.get("reason") or "recenter_not_created",
                    }
                )
                continue

            audit_entry = append_trainer_audit_event(
                context_profile=profile,
                event_type="scheduled_recenter_created",
                payload={
                    "source_session_id": str(source_session.id),
                    "recenter_session_id": str(new_session.id),
                    "interval_days": interval_days,
                },
            )
            created.append(
                {
                    "context_profile_id": str(profile.id),
                    "context_profile_name": profile.name,
                    "source_session_id": str(source_session.id),
                    "recenter_session_id": str(new_session.id),
                    "audit_recorded_at": audit_entry.get("recorded_at"),
                }
            )

        return {
            "organization_id": str(organization.id),
            "created_count": len(created),
            "skipped_count": len(skipped),
            "created": created,
            "skipped": skipped,
        }
