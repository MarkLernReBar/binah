"""The TaskOutbox schedule family that drives connected-source pulls.

**Task name:** ``connected_sources.run_scheduled_pull_for_organization``

**Expected schedule:** hourly, from UTC hour 0 — up to 24 admissions per
organization per day, one durable ``TaskOutbox`` row per organization per UTC
hour (``PeriodicCadence.hourly_from_offset(0)`` keys the request hash on the
hour, so every tick inside one hour collapses onto the single admitted row).

Why hourly and not per-minute: a pull is an outbound provider read plus a review
proposal per changed item. Each run is bounded to
``sync.MAX_PAGES_PER_SCHEDULED_RUN`` pages and the stored cursor carries the
continuation, so a backlog drains over successive hours instead of one long run.

What admits a candidate: a workspace that has at least one ENABLED connection
whose material the workspace consented to review. A workspace with no sources
admits no row at all, so an installation that never connects anything pays
nothing.

Learning-profile gate: ``learning_cell_eligible=False``. A pull makes outbound
provider requests, and a learning-only cell is defined as the profile that runs no
outbound sync, so this family is correctly silent there rather than made an
exception to its own definition.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any, Iterable

from django.utils import timezone

from task_outbox.contracts import Principal, SystemPrincipal, WorkLane
from task_outbox.periodic_cadence import PeriodicCadence
from task_outbox.schedule_registry import (
    ScheduleFamily,
    family_admitted_for_current_profile,
    register_schedule_family,
)

from .models import SourceConnection

SCHEDULED_PULL_FAMILY_KEY = "connected_sources.scheduled_pull"
SCHEDULED_PULL_TASK_NAME = "connected_sources.run_scheduled_pull_for_organization"
SCHEDULED_PULL_CADENCE = PeriodicCadence.hourly_from_offset(hour_offset=0)


def _scheduled_pull_candidates(organization: Any, using: str) -> Iterable[datetime]:
    if not family_admitted_for_current_profile(learning_cell_eligible=False):
        return
    has_source = (
        SourceConnection.all_objects.using(using)
        .filter(
            organization_id=getattr(organization, "pk", None),
            enabled=True,
            share_with_workspace=True,
        )
        .exists()
    )
    if has_source:
        yield timezone.now()


def _scheduled_pull_is_due(candidate: datetime) -> bool:
    return SCHEDULED_PULL_CADENCE.is_due(candidate)


def _scheduled_pull_payload(organization: Any, candidate: datetime) -> dict[str, Any]:
    return {"args": [], "kwargs": {"organization_id": str(organization.pk)}}


def _scheduled_pull_request_hash(organization: Any, candidate: datetime) -> str:
    period_key = SCHEDULED_PULL_CADENCE.period_key(candidate)
    return hashlib.sha256(
        f"{SCHEDULED_PULL_TASK_NAME}:{organization.pk}:{period_key}".encode("utf-8")
    ).hexdigest()


def _scheduled_pull_principal(organization: Any, candidate: datetime) -> Principal:
    return SystemPrincipal(
        name="connected-sources-pull-beat",
        grant="connected_sources.scheduled_pull.schedule",
    )


SCHEDULED_PULL_SCHEDULE_FAMILY = ScheduleFamily(
    family_key=SCHEDULED_PULL_FAMILY_KEY,
    task_name=SCHEDULED_PULL_TASK_NAME,
    lane=WorkLane.BEAT_FANOUT,
    candidate_rows=_scheduled_pull_candidates,
    is_due=_scheduled_pull_is_due,
    build_payload=_scheduled_pull_payload,
    build_request_hash=_scheduled_pull_request_hash,
    build_principal=_scheduled_pull_principal,
    priority=0,
)


def register_connected_sources_schedule_families() -> None:
    register_schedule_family(SCHEDULED_PULL_SCHEDULE_FAMILY)


__all__ = [
    "SCHEDULED_PULL_CADENCE",
    "SCHEDULED_PULL_FAMILY_KEY",
    "SCHEDULED_PULL_SCHEDULE_FAMILY",
    "SCHEDULED_PULL_TASK_NAME",
    "register_connected_sources_schedule_families",
]
