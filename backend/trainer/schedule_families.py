"""TaskOutbox ScheduleFamily registration for trainer scheduled re-centering.

Ported from ``backend/trainer/schedule_families.py``.

``trainer.tasks.run_scheduled_recentering_for_organization`` is driven by the
generic TaskOutbox schedule fan-out (``task_outbox.schedule_registry``), not by a
per-tenant Celery-beat entry. Exactly one dispatch authority remains for this
family: the fan-out beat's own ``TASK_OUTBOX_FANOUT_INTERVAL_MINUTES`` cadence.

LEARNING-CELL ELIGIBILITY IS NOT A DETAIL. The retired beat entry ran for every
profile, including learning-only cells, so this family passes
``learning_cell_eligible=True``. Passing False would quietly drop it from every
learning-only cell — a silent regression against the behavior it replaces, which
is exactly the kind of defect this port exists to avoid.

ADMISSION MIRRORS THE LEAF'S PERMANENT HALF ONLY. The family admits an
organization when at least one active profile could EVER be re-centered
(calibration present, review status qualifying). The leaf's two transient checks
(``recent_recentering_exists``, ``no_applied_session``) are re-evaluated on every
run and are deliberately NOT admission gates: admitting on them would make an
organization whose window just closed stop accruing a schedule row at all,
rather than accruing one the leaf legitimately skips that cycle.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any, Iterable

from django.utils import timezone

from tenancy.rls import tenant_database_unit_if_unbound

from task_outbox.contracts import Principal, SystemPrincipal, WorkLane
from task_outbox.periodic_cadence import PeriodicCadence
from task_outbox.schedule_registry import (
    ScheduleFamily,
    family_admitted_for_current_profile,
    register_schedule_family,
)

TRAINER_SCHEDULED_RECENTERING_FAMILY_KEY = "trainer.scheduled_recentering"
TRAINER_SCHEDULED_RECENTERING_TASK_NAME = "trainer.run_scheduled_recentering_for_organization"

#: The retired beat entry ran ``crontab(hour=5, minute=0)`` -- fires exactly ONCE
#: per day. ``PeriodicCadence.daily_at_hour`` is the named constructor for that
#: shape; ``hourly_from_offset`` is the wrong one and looks identical at a glance.
TRAINER_SCHEDULED_RECENTERING_UTC_HOUR = 5
TRAINER_SCHEDULED_RECENTERING_CADENCE = PeriodicCadence.daily_at_hour(
    TRAINER_SCHEDULED_RECENTERING_UTC_HOUR
)

#: Exact match of the permanent half of ``scheduled_recenter.py``'s skip
#: conditions. Kept as a literal set rather than importing the leaf's constant so
#: a future edit to the leaf cannot silently redefine who has a schedule row.
_QUALIFYING_TRAINER_REVIEW_STATUSES = {"accepted_by_admin", "pending_admin_review"}


def _trainer_scheduled_recentering_has_qualifying_profile(organization: Any, using: str) -> bool:
    """Whether ``organization`` has at least one profile the leaf could re-center.

    Reads the nested ``source_overrides`` JSON exactly the way the leaf does, in
    Python rather than as an ORM JSON-key filter, so the two cannot disagree about
    who qualifies.
    """

    from context_profiles.models import ContextProfile

    profiles = ContextProfile.objects.using(using).filter(
        organization=organization, is_active=True
    )
    for profile in profiles:
        overrides = dict(profile.source_overrides or {})
        calibration = dict(overrides.get("trainer_calibration") or {})
        if not calibration.get("session_id"):
            continue
        review_status = str(overrides.get("trainer_review_status") or "")
        if review_status in _QUALIFYING_TRAINER_REVIEW_STATUSES:
            return True
    return False


def _trainer_scheduled_recentering_candidate_rows(organization: Any, using: str) -> Iterable[datetime]:
    """Yield at most one candidate: the moment this fan-out tick evaluated.

    Does NOT yield unconditionally. An organization with no qualifying profile
    makes the task an immediate no-op for every profile it would consider, and
    admitting a durable row for it every day would be permanent landfill — nothing
    purges settled TaskOutbox rows today.
    """

    if not family_admitted_for_current_profile(learning_cell_eligible=True):
        return

    with tenant_database_unit_if_unbound(organization.pk, using=using):
        qualifies = _trainer_scheduled_recentering_has_qualifying_profile(organization, using)
    if qualifies:
        yield timezone.now()


def _trainer_scheduled_recentering_is_due(candidate: datetime) -> bool:
    """Gate on the 05:00 UTC window the retired beat entry used.

    A pure delegation to the cadence: the profile/eligibility gates live only in
    ``candidate_rows``, evaluated first in the same fan-out pass.
    """

    return TRAINER_SCHEDULED_RECENTERING_CADENCE.is_due(candidate)


def _trainer_scheduled_recentering_build_payload(organization: Any, candidate: datetime) -> dict:
    """Match ``run_scheduled_recentering_for_organization(organization_id=...)`` exactly.

    Constant per organization — the bucket lives only in the request hash. A
    payload that varied with the bucket would raise ``RequestHashCollisionError``
    on a replay, which the fan-out does not catch and which would abort the whole
    shard. ``interval_days`` is deliberately omitted: the task defaults it.
    """

    return {"args": [], "kwargs": {"organization_id": str(organization.pk)}}


def _trainer_scheduled_recentering_build_request_hash(organization: Any, candidate: datetime) -> str:
    """The once-per-UTC-day idempotency key, and the cadence mechanism itself."""

    bucket = TRAINER_SCHEDULED_RECENTERING_CADENCE.period_key(candidate)
    return hashlib.sha256(
        f"{TRAINER_SCHEDULED_RECENTERING_TASK_NAME}:{organization.pk}:{bucket}".encode("utf-8")
    ).hexdigest()


def _trainer_scheduled_recentering_build_principal(organization: Any, candidate: datetime) -> Principal:
    return SystemPrincipal(
        name="trainer-scheduled-recentering-beat",
        grant="trainer.scheduled_recentering.schedule",
    )


TRAINER_SCHEDULED_RECENTERING_SCHEDULE_FAMILY = ScheduleFamily(
    family_key=TRAINER_SCHEDULED_RECENTERING_FAMILY_KEY,
    task_name=TRAINER_SCHEDULED_RECENTERING_TASK_NAME,
    lane=WorkLane.BEAT_FANOUT,
    candidate_rows=_trainer_scheduled_recentering_candidate_rows,
    is_due=_trainer_scheduled_recentering_is_due,
    build_payload=_trainer_scheduled_recentering_build_payload,
    build_request_hash=_trainer_scheduled_recentering_build_request_hash,
    build_principal=_trainer_scheduled_recentering_build_principal,
    priority=0,
)


def register_trainer_schedule_families() -> None:
    """Called from ``TrainerConfig.ready``. Idempotent (registry compares families)."""

    register_schedule_family(TRAINER_SCHEDULED_RECENTERING_SCHEDULE_FAMILY)
