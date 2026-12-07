"""TaskOutbox schedule registration for bounded knowledge retention."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone as dt_timezone
from typing import Any, Iterable

from django.utils import timezone

from task_outbox.contracts import Principal, SystemPrincipal, WorkLane
from task_outbox.periodic_cadence import PeriodicCadence
from task_outbox.schedule_registry import (
    ScheduleFamily,
    family_admitted_for_current_profile,
    register_schedule_family,
)

from .consolidation import CONSOLIDATION_TASK_NAME, DREAMING_JOB, FLAG
from .models import AcceptedKnowledgeInvalidation, AcceptedKnowledgeProjection, KnowledgeObject

RETENTION_CLEANUP_FAMILY_KEY = "organization_knowledge.retention_cleanup"
RETENTION_CLEANUP_TASK_NAME = "organization_knowledge.run_retention_cleanup_for_organization"
RETENTION_CLEANUP_UTC_HOUR = 0
RETENTION_CLEANUP_LIMIT = 1_000
RETENTION_CLEANUP_CADENCE = PeriodicCadence.daily_at_hour(RETENTION_CLEANUP_UTC_HOUR)


def _utc_day_boundary(at: datetime) -> datetime:
    if at.tzinfo is None or at.tzinfo.utcoffset(at) is None:
        raise ValueError("retention cadence requires a timezone-aware datetime")
    return at.astimezone(dt_timezone.utc).replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )


def _retention_cleanup_candidate_rows(
    organization: Any,
    using: str,
) -> Iterable[datetime]:
    """Yield one stable UTC boundary only when this tenant has expired work."""

    if not family_admitted_for_current_profile(learning_cell_eligible=True):
        return
    as_of = _utc_day_boundary(timezone.now())
    has_expired = (
        KnowledgeObject.all_objects.using(using)
        .filter(
            organization=organization,
            status=KnowledgeObject.Status.ACTIVE,
            retention_until__isnull=False,
            retention_until__lte=as_of,
        )
        .exists()
    )
    if has_expired:
        yield as_of


def _retention_cleanup_is_due(candidate: datetime) -> bool:
    return RETENTION_CLEANUP_CADENCE.is_due(candidate)


def _retention_cleanup_build_payload(
    organization: Any,
    candidate: datetime,
) -> dict[str, Any]:
    as_of = _utc_day_boundary(candidate)
    return {
        "args": [],
        "kwargs": {
            "organization_id": str(organization.pk),
            "as_of": as_of.isoformat(),
        },
    }


def _retention_cleanup_build_request_hash(
    organization: Any,
    candidate: datetime,
) -> str:
    period = RETENTION_CLEANUP_CADENCE.period_key(_utc_day_boundary(candidate))
    return hashlib.sha256(
        f"{RETENTION_CLEANUP_TASK_NAME}:{organization.pk}:{period}".encode("utf-8")
    ).hexdigest()


def _retention_cleanup_build_principal(
    organization: Any,
    candidate: datetime,
) -> Principal:
    return SystemPrincipal(
        name="organization-knowledge-retention-beat",
        grant="organization_knowledge.retention_cleanup.schedule",
    )


RETENTION_CLEANUP_SCHEDULE_FAMILY = ScheduleFamily(
    family_key=RETENTION_CLEANUP_FAMILY_KEY,
    task_name=RETENTION_CLEANUP_TASK_NAME,
    lane=WorkLane.BEAT_FANOUT,
    candidate_rows=_retention_cleanup_candidate_rows,
    is_due=_retention_cleanup_is_due,
    build_payload=_retention_cleanup_build_payload,
    build_request_hash=_retention_cleanup_build_request_hash,
    build_principal=_retention_cleanup_build_principal,
    priority=0,
)


GRAPH_SNAPSHOT_FAMILY_KEY = "organization_knowledge.graph_snapshot"
GRAPH_SNAPSHOT_TASK_NAME = "organization_knowledge.run_graph_snapshot_for_organization"
GRAPH_SNAPSHOT_UTC_HOUR = 1
GRAPH_SNAPSHOT_CADENCE = PeriodicCadence.daily_at_hour(GRAPH_SNAPSHOT_UTC_HOUR)


def _graph_snapshot_candidate_rows(
    organization: Any,
    using: str,
) -> Iterable[datetime]:
    """Yield one candidate only when this tenant holds accepted knowledge.

    The fan-out runs outside any request bind and sets no organization
    ContextVar (``task_outbox/fanout.py`` UNIT B1/B2), so the scoped manager is
    unusable here in BOTH flag states: with ``TENANT_SCOPED_MANAGERS_ENABLED``
    off it does not filter at all, and with it on it returns ``.none()``
    because no organization is bound. The explicit ``organization=`` predicate
    on the fan-out-resolved ``using`` alias keeps the tenant filter visible at
    the read site, exactly like the retention family above. The candidate is
    the fan-out tick itself -- the ``daily_at_hour`` cadence gates the hour and
    keys the request hash on the UTC day, so every tick at or after the offset
    that same day collapses onto one durable admission.
    """

    if not family_admitted_for_current_profile(learning_cell_eligible=True):
        return
    invalidated_revision_ids = (
        AcceptedKnowledgeInvalidation.all_objects.using(using)
        .filter(organization=organization)
        .values("revision_id")
    )
    has_accepted = (
        AcceptedKnowledgeProjection.all_objects.using(using)
        .filter(
            organization=organization,
            status=AcceptedKnowledgeProjection.Status.ACTIVE,
            current_revision_id__isnull=False,
        )
        .exclude(current_revision_id__in=invalidated_revision_ids)
        .exists()
    )
    if has_accepted:
        yield timezone.now()


def _graph_snapshot_is_due(candidate: datetime) -> bool:
    return GRAPH_SNAPSHOT_CADENCE.is_due(candidate)


def _graph_snapshot_build_payload(
    organization: Any,
    candidate: datetime,
) -> dict[str, Any]:
    as_of = _utc_day_boundary(candidate)
    return {
        "args": [],
        "kwargs": {
            "organization_id": str(organization.pk),
            "as_of": as_of.isoformat(),
        },
    }


def _graph_snapshot_build_request_hash(
    organization: Any,
    candidate: datetime,
) -> str:
    period = GRAPH_SNAPSHOT_CADENCE.period_key(_utc_day_boundary(candidate))
    return hashlib.sha256(
        f"{GRAPH_SNAPSHOT_TASK_NAME}:{organization.pk}:{period}".encode("utf-8")
    ).hexdigest()


def _graph_snapshot_build_principal(
    organization: Any,
    candidate: datetime,
) -> Principal:
    return SystemPrincipal(
        name="organization-knowledge-graph-snapshot-beat",
        grant="organization_knowledge.graph_snapshot.schedule",
    )


GRAPH_SNAPSHOT_SCHEDULE_FAMILY = ScheduleFamily(
    family_key=GRAPH_SNAPSHOT_FAMILY_KEY,
    task_name=GRAPH_SNAPSHOT_TASK_NAME,
    lane=WorkLane.BEAT_FANOUT,
    candidate_rows=_graph_snapshot_candidate_rows,
    is_due=_graph_snapshot_is_due,
    build_payload=_graph_snapshot_build_payload,
    build_request_hash=_graph_snapshot_build_request_hash,
    build_principal=_graph_snapshot_build_principal,
    priority=0,
)


CONSOLIDATION_FAMILY_KEY = "organization_knowledge.consolidation"
CONSOLIDATION_UTC_HOUR = 2
CONSOLIDATION_CADENCE = PeriodicCadence.daily_at_hour(CONSOLIDATION_UTC_HOUR)


def _consolidation_candidate_rows(
    organization: Any,
    using: str,
) -> Iterable[datetime]:
    """Yield one candidate only when this tenant turned the Nightly review on.

    The flag gate mirrors the reflection family (``knowledge_reflection_enabled``)
    and the fan-out read mirrors the graph snapshot family: the explicit
    ``organization=`` predicate keeps the tenant filter visible at the read
    site on the fan-out-resolved ``using`` alias.
    """

    if not family_admitted_for_current_profile(learning_cell_eligible=True):
        return
    if (organization.settings or {}).get("knowledge_consolidation_enabled") is not True:
        return
    has_accepted = (
        AcceptedKnowledgeProjection.all_objects.using(using)
        .filter(
            organization=organization,
            status=AcceptedKnowledgeProjection.Status.ACTIVE,
            current_revision_id__isnull=False,
        )
        .exists()
    )
    if has_accepted:
        yield timezone.now()


def _consolidation_is_due(candidate: datetime) -> bool:
    return CONSOLIDATION_CADENCE.is_due(candidate)


def _consolidation_build_payload(
    organization: Any,
    candidate: datetime,
) -> dict[str, Any]:
    as_of = _utc_day_boundary(candidate)
    return {
        "args": [],
        "kwargs": {
            "organization_id": str(organization.pk),
            "as_of": as_of.isoformat(),
        },
    }


def _consolidation_build_request_hash(
    organization: Any,
    candidate: datetime,
) -> str:
    period = CONSOLIDATION_CADENCE.period_key(_utc_day_boundary(candidate))
    return hashlib.sha256(
        f"{CONSOLIDATION_TASK_NAME}:{organization.pk}:{period}".encode("utf-8")
    ).hexdigest()


def _consolidation_build_principal(
    organization: Any,
    candidate: datetime,
) -> Principal:
    return SystemPrincipal(
        name="organization-knowledge-consolidation-beat",
        grant="organization_knowledge.consolidation.schedule",
    )


CONSOLIDATION_SCHEDULE_FAMILY = ScheduleFamily(
    family_key=CONSOLIDATION_FAMILY_KEY,
    task_name=CONSOLIDATION_TASK_NAME,
    lane=WorkLane.BEAT_FANOUT,
    candidate_rows=_consolidation_candidate_rows,
    is_due=_consolidation_is_due,
    build_payload=_consolidation_build_payload,
    build_request_hash=_consolidation_build_request_hash,
    build_principal=_consolidation_build_principal,
    priority=0,
)


DREAMING_FAMILY_KEY = "organization_knowledge.dreaming"
DREAMING_UTC_HOUR = CONSOLIDATION_UTC_HOUR
DREAMING_CADENCE = PeriodicCadence.daily_at_hour(DREAMING_UTC_HOUR)


def _dreaming_candidate_rows(
    organization: Any,
    using: str,
) -> Iterable[datetime]:
    """Yield one candidate for every organization that turned the Nightly review on.

    Dreaming reads platform state, not accepted knowledge, so unlike the consolidation
    family it does not look for an accepted projection. The flag alone admits it.
    """

    if not family_admitted_for_current_profile(learning_cell_eligible=True):
        return
    if (organization.settings or {}).get(FLAG) is not True:
        return
    yield timezone.now()


def _dreaming_is_due(candidate: datetime) -> bool:
    return DREAMING_CADENCE.is_due(candidate)


def _dreaming_build_payload(
    organization: Any,
    candidate: datetime,
) -> dict[str, Any]:
    as_of = _utc_day_boundary(candidate)
    return {
        "args": [],
        "kwargs": {
            "organization_id": str(organization.pk),
            "as_of": as_of.isoformat(),
            "job": DREAMING_JOB,
        },
    }


def _dreaming_build_request_hash(
    organization: Any,
    candidate: datetime,
) -> str:
    # The job name sits in the hash because this family shares the consolidation task
    # name: without it the two families would collide on one (organization, request_hash).
    period = DREAMING_CADENCE.period_key(_utc_day_boundary(candidate))
    return hashlib.sha256(
        f"{CONSOLIDATION_TASK_NAME}:{DREAMING_JOB}:{organization.pk}:{period}".encode("utf-8")
    ).hexdigest()


def _dreaming_build_principal(
    organization: Any,
    candidate: datetime,
) -> Principal:
    return SystemPrincipal(
        name="organization-knowledge-dreaming-beat",
        grant="organization_knowledge.dreaming.schedule",
    )


DREAMING_SCHEDULE_FAMILY = ScheduleFamily(
    family_key=DREAMING_FAMILY_KEY,
    task_name=CONSOLIDATION_TASK_NAME,
    lane=WorkLane.BEAT_FANOUT,
    candidate_rows=_dreaming_candidate_rows,
    is_due=_dreaming_is_due,
    build_payload=_dreaming_build_payload,
    build_request_hash=_dreaming_build_request_hash,
    build_principal=_dreaming_build_principal,
    priority=0,
)


def register_organization_knowledge_schedule_families() -> None:
    register_schedule_family(RETENTION_CLEANUP_SCHEDULE_FAMILY)
    register_schedule_family(GRAPH_SNAPSHOT_SCHEDULE_FAMILY)
    register_schedule_family(REFLECTION_SCHEDULE_FAMILY)
    register_schedule_family(CONSOLIDATION_SCHEDULE_FAMILY)
    register_schedule_family(DREAMING_SCHEDULE_FAMILY)


__all__ = [
    "CONSOLIDATION_CADENCE",
    "CONSOLIDATION_FAMILY_KEY",
    "CONSOLIDATION_SCHEDULE_FAMILY",
    "CONSOLIDATION_TASK_NAME",
    "CONSOLIDATION_UTC_HOUR",
    "DREAMING_CADENCE",
    "DREAMING_FAMILY_KEY",
    "DREAMING_SCHEDULE_FAMILY",
    "DREAMING_UTC_HOUR",
    "GRAPH_SNAPSHOT_CADENCE",
    "GRAPH_SNAPSHOT_FAMILY_KEY",
    "GRAPH_SNAPSHOT_SCHEDULE_FAMILY",
    "GRAPH_SNAPSHOT_TASK_NAME",
    "GRAPH_SNAPSHOT_UTC_HOUR",
    "RETENTION_CLEANUP_CADENCE",
    "RETENTION_CLEANUP_FAMILY_KEY",
    "RETENTION_CLEANUP_LIMIT",
    "RETENTION_CLEANUP_SCHEDULE_FAMILY",
    "RETENTION_CLEANUP_TASK_NAME",
    "RETENTION_CLEANUP_UTC_HOUR",
    "register_organization_knowledge_schedule_families",
]


REFLECTION_TASK_NAME = "organization_knowledge.run_knowledge_reflection"


def _reflection_candidates(organization, using):
    if not family_admitted_for_current_profile(learning_cell_eligible=True):
        return
    if (organization.settings or {}).get("knowledge_reflection_enabled") is True:
        yield _utc_day_boundary(timezone.now())


REFLECTION_SCHEDULE_FAMILY = ScheduleFamily(
    family_key="organization_knowledge.reflection",
    task_name=REFLECTION_TASK_NAME,
    lane=WorkLane.BEAT_FANOUT,
    candidate_rows=_reflection_candidates,
    is_due=_retention_cleanup_is_due,
    build_payload=_retention_cleanup_build_payload,
    build_request_hash=lambda organization, candidate: hashlib.sha256(
        f"{REFLECTION_TASK_NAME}:{organization.pk}:{_utc_day_boundary(candidate).date()}:v1".encode()
    ).hexdigest(),
    build_principal=lambda organization, candidate: SystemPrincipal(
        name="organization-knowledge-reflection", grant="organization_knowledge.reflection.schedule"),
    priority=0,
)
