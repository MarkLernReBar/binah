"""Terminal settlement primitives for authority-bound durable work."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from django.utils import timezone

from task_outbox.authority import (
    AuthorityEffectAlreadySatisfied,
    AuthorityValidationDenied,
    validate_pre_effect_authority,
)
from task_outbox.contracts import EngineStageBoundEffectAuthority, WorkStatus
from task_outbox.models import TaskOutbox

ENGINE_RUN_NOT_RUNNING = "engine_run_not_running"
ENGINE_RUN_QUEUED_STATUSES = (
    WorkStatus.PENDING,
    WorkStatus.RETRY_PENDING,
    WorkStatus.RELEASED,
)


@dataclass(frozen=True, slots=True)
class EngineRunSettlement:
    done: int
    cancelled: int


def settle_engine_run_queued_work(
    *,
    organization_id: UUID,
    engine_run_id: UUID,
    using: str,
) -> EngineRunSettlement:
    """Adjudicate queued engine-stage work for one terminal run.

    Durable step checkpoints win: already-satisfied effects become ``done``.
    Revoked pending/retry/released effects become ``cancelled``. Running rows
    deliberately retain their worker lease; worker and lease-recovery paths
    prevent those rows from re-arming queued work after terminalization.
    """

    if not isinstance(using, str) or not using.strip():
        raise ValueError("using must name the owning organization database")
    rows = list(
        TaskOutbox.all_objects.using(using)
        .select_for_update()
        .filter(
            organization_id=organization_id,
            authority_ref__kind=EngineStageBoundEffectAuthority.kind,
            authority_ref__engine_run_id=str(engine_run_id),
            status__in=ENGINE_RUN_QUEUED_STATUSES,
        )
        .order_by("id")
    )
    done_ids: list[UUID] = []
    cancelled_ids_by_reason: dict[str, list[UUID]] = {}
    for row in rows:
        try:
            validate_pre_effect_authority(
                org_id=row.organization_id,
                principal=row.principal,
                authority_ref=row.authority_ref,
            )
        except AuthorityEffectAlreadySatisfied:
            done_ids.append(row.id)
        except AuthorityValidationDenied as exc:
            cancelled_ids_by_reason.setdefault(exc.reason_code, []).append(row.id)
        else:
            raise RuntimeError(
                "terminal engine run left queued work with live execution authority"
            )

    settled_at = timezone.now()
    done = 0
    if done_ids:
        done = (
            TaskOutbox.all_objects.using(using)
            .filter(
                id__in=done_ids,
                status__in=ENGINE_RUN_QUEUED_STATUSES,
            )
            .update(
                status=WorkStatus.DONE,
                safe_error_code="",
                released_at=None,
                started_at=None,
                lease_expires_at=None,
                completed_at=settled_at,
                updated_at=settled_at,
            )
        )
        if done != len(done_ids):
            raise RuntimeError("checkpointed outbox settlement lost its row fence")
    cancelled = 0
    for reason_code, row_ids in cancelled_ids_by_reason.items():
        updated = (
            TaskOutbox.all_objects.using(using)
            .filter(
                id__in=row_ids,
                status__in=ENGINE_RUN_QUEUED_STATUSES,
            )
            .update(
                status=WorkStatus.CANCELLED,
                safe_error_code=reason_code,
                released_at=None,
                started_at=None,
                lease_expires_at=None,
                completed_at=settled_at,
                updated_at=settled_at,
            )
        )
        if updated != len(row_ids):
            raise RuntimeError("cancelled outbox settlement lost its row fence")
        cancelled += updated
    return EngineRunSettlement(done=done, cancelled=cancelled)
