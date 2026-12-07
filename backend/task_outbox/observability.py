"""Typed, tenant-safe metrics for the durable async work substrate."""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Protocol, Sequence
from uuid import UUID

from task_outbox.contracts import WorkLane

logger = logging.getLogger(__name__)

ASYNC_METRIC_NAMES = (
    "pending",
    "released",
    "running",
    "oldest_pending_age",
    "release_skips",
    "ticket_dwell",
    "lease_expiry",
    "poison_count",
    "tick_heartbeat",
    "tick_duration",
    "tick_releases",
    # D25 A8/A9 — admission-side (task_outbox/publisher.py, global_ops.py).
    "admission_outcome",
    "global_work_not_allowlisted",
    # Task-dispatcher counters (D25 A8/A9). Content-free: a count and a
    # (cell, organization, lane, reason) dimension set, same as every metric
    # above -- never work-item payload/principal content.
    #
    # THERE ARE NO DLQ METRICS. The source reconciled SQS dead-letter queues and
    # reported per-message and whole-queue outcomes here. This product's broker is
    # Redis and a dead delivery is a ``TaskOutboxDeadLetter`` row, so those points
    # have no emitter -- and a declared metric nobody emits is a dashboard panel
    # that reads zero forever.
    "ready_envelope_published",
    "backstop_shard_heartbeat",
    "fanout_shard_heartbeat",
)

_COUNT_METRICS = frozenset(
    {
        "pending",
        "released",
        "running",
        "release_skips",
        "lease_expiry",
        "poison_count",
        "tick_heartbeat",
        "tick_releases",
        "admission_outcome",
        "global_work_not_allowlisted",
        "ready_envelope_published",
        "backstop_shard_heartbeat",
        "fanout_shard_heartbeat",
    }
)
_MAX_METRICS = frozenset({"oldest_pending_age", "ticket_dwell", "tick_duration"})


def _required_text(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def _finite_nonnegative(value: object, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field} must be numeric")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{field} must be finite")
    if result < 0:
        raise ValueError(f"{field} must be nonnegative")
    return result


def _aware(value: datetime, *, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"{field} must be a timezone-aware datetime")
    return value


@dataclass(frozen=True, slots=True)
class MetricDimensions:
    cell: str
    organization: UUID
    lane: str
    status_or_reason: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "cell", _required_text(self.cell, field="cell"))
        object.__setattr__(self, "organization", UUID(str(self.organization)))
        if self.lane not in WorkLane.values:
            raise ValueError(f"lane must be one of {', '.join(WorkLane.values)}")
        object.__setattr__(
            self,
            "status_or_reason",
            _required_text(self.status_or_reason, field="status_or_reason"),
        )

    def to_cloudwatch(self) -> dict[str, str]:
        return {
            # No ``org`` dimension: CloudWatch disables a metric filter past about
            # 1,000 dimension combinations, so an organization id is never a
            # dimension (Platform Ops Events). ``test_cloudwatch_sink_guard``
            # pins this and forbids wiring CloudWatchMetricSink at all.
            "cell": self.cell,
            "lane": self.lane,
            "status_or_reason": self.status_or_reason,
        }


@dataclass(frozen=True, slots=True)
class MetricPoint:
    name: str
    value: float
    unit: str
    dimensions: MetricDimensions
    timestamp: datetime

    def __post_init__(self) -> None:
        if self.name not in ASYNC_METRIC_NAMES:
            raise ValueError(f"unsupported async metric: {self.name}")
        object.__setattr__(self, "value", _finite_nonnegative(self.value, field="value"))
        expected_unit = "Count" if self.name in _COUNT_METRICS else "Seconds"
        if self.unit != expected_unit:
            raise ValueError(f"{self.name} must use unit {expected_unit}")
        if not isinstance(self.dimensions, MetricDimensions):
            raise TypeError("dimensions must be MetricDimensions")
        _aware(self.timestamp, field="timestamp")

    def to_cloudwatch(self) -> dict[str, object]:
        return {
            "MetricName": self.name,
            "Dimensions": [
                {"Name": name, "Value": value}
                for name, value in self.dimensions.to_cloudwatch().items()
            ],
            "Timestamp": self.timestamp,
            "Value": self.value,
            "Unit": self.unit,
        }


class AsyncMetricSink(Protocol):
    async def emit(self, points: Sequence[MetricPoint]) -> None: ...


class LoggingMetricSink:
    """Content-free typed heartbeat sink for the existing container log path.

    Shared by every default metric sink in this package (``task_outbox/tasks.py``'s
    drain/sweep, ``dispatcher.py``'s fan-out/backstop/due-schedule sweep,
    ``publisher.py``'s admission path, and
    ``global_ops.py``) so there is exactly one such sink implementation.
    ``publisher.py`` and ``global_ops.py`` each carried a byte-identical private
    ``_LoggingMetricSink`` until 2026-07-26; import this one rather than
    reintroducing a copy.

    Platform Ops Events (P1b): an allowlist of points (see
    ``task_outbox.ops_events.ROUTED_METRIC_EVENTS``) is written as an ops event
    instead. Every other point, and any routed point the ops path fails to
    write, gets the plaintext line below, byte for byte as before (plan §2b,
    G1.6): the scheduler never depends on the ops path working. Only strict mode
    (tests, CI) lets an ops-path fault propagate, so it cannot hide a bug.
    """

    async def emit(self, points: Sequence[MetricPoint]) -> None:
        for point in points:
            if _routed_to_ops_event(point):
                continue
            write_plaintext_metric_line(point)


def write_plaintext_metric_line(point: MetricPoint) -> None:
    """The pre-ops-events line, unchanged. Also the G1.6 fallback."""

    logger.info(
        "task_outbox_metric name=%s value=%s unit=%s cell=%s org=%s lane=%s reason=%s",
        point.name,
        point.value,
        point.unit,
        point.dimensions.cell,
        point.dimensions.organization,
        point.dimensions.lane,
        point.dimensions.status_or_reason,
    )


def _ops_events_strict() -> bool:
    try:
        from task_outbox.ops_contract import ops_events_strict

        return ops_events_strict()
    except Exception:  # noqa: BLE001 - an unimportable ops path is not strict
        return False


def _routed_to_ops_event(point: MetricPoint) -> bool:
    """True only when the point was written as an ops event.

    The import is inside the try so even a broken ops package falls back to the
    plaintext line rather than breaking this module's import.
    """

    try:
        from task_outbox.ops_events import route_metric_point

        return route_metric_point(point)
    except Exception:
        if _ops_events_strict():
            raise
        return False


def emit_drain_summary_best_effort(*, summary: dict[str, int], duration_seconds: float) -> None:
    """The beat drain's cell-level summary, with a plaintext fallback (G1.6).

    Never raises outside strict mode. Called only from the beat task.
    """

    try:
        from task_outbox.ops_events import emit_drain_summary

        if emit_drain_summary(summary=summary, duration_seconds=duration_seconds):
            return
    except Exception:
        if _ops_events_strict():
            raise
    logger.info(
        "task_outbox_drain_summary organizations=%s lanes=%s released=%s published=%s "
        "failed=%s duration=%s",
        summary.get("organizations", 0),
        summary.get("lanes", 0),
        summary.get("released", 0),
        summary.get("published", 0),
        summary.get("failed", 0),
        duration_seconds,
    )


class CloudWatchMetricSink:
    """CloudWatch adapter with no client construction or eager I/O."""

    def __init__(self, *, client: object, namespace: str = "binah/TaskOutbox") -> None:
        if not hasattr(client, "put_metric_data"):
            raise TypeError("client must provide put_metric_data")
        self._client = client
        self._namespace = _required_text(namespace, field="namespace")

    async def emit(self, points: Sequence[MetricPoint]) -> None:
        validated = tuple(points)
        if not all(isinstance(point, MetricPoint) for point in validated):
            raise TypeError("points must contain only MetricPoint values")
        for offset in range(0, len(validated), 1000):
            batch = validated[offset : offset + 1000]
            await asyncio.to_thread(
                self._client.put_metric_data,
                Namespace=self._namespace,
                MetricData=[point.to_cloudwatch() for point in batch],
            )


def _point(
    *,
    name: str,
    value: float,
    cell: str,
    organization: UUID,
    lane: str,
    reason: str,
    observed_at: datetime,
) -> MetricPoint:
    return MetricPoint(
        name=name,
        value=value,
        unit="Count" if name in _COUNT_METRICS else "Seconds",
        dimensions=MetricDimensions(cell, organization, lane, reason),
        timestamp=observed_at,
    )


async def emit_queue_metrics(
    *,
    sink: AsyncMetricSink,
    cell: str,
    organization: UUID,
    lane: str,
    pending: int,
    released: int,
    running: int,
    oldest_pending_age: float,
    observed_at: datetime,
) -> None:
    await sink.emit(
        (
            _point(
                name="pending",
                value=pending,
                reason="pending",
                cell=cell,
                organization=organization,
                lane=lane,
                observed_at=observed_at,
            ),
            _point(
                name="released",
                value=released,
                reason="released",
                cell=cell,
                organization=organization,
                lane=lane,
                observed_at=observed_at,
            ),
            _point(
                name="running",
                value=running,
                reason="running",
                cell=cell,
                organization=organization,
                lane=lane,
                observed_at=observed_at,
            ),
            _point(
                name="oldest_pending_age",
                value=oldest_pending_age,
                reason="pending",
                cell=cell,
                organization=organization,
                lane=lane,
                observed_at=observed_at,
            ),
        )
    )


async def emit_release_metrics(
    *,
    sink: AsyncMetricSink,
    cell: str,
    organization: UUID,
    lane: str,
    release_skips: int,
    ticket_dwell: float,
    observed_at: datetime,
) -> None:
    await sink.emit(
        (
            _point(
                name="release_skips",
                value=release_skips,
                reason="capacity",
                cell=cell,
                organization=organization,
                lane=lane,
                observed_at=observed_at,
            ),
            _point(
                name="ticket_dwell",
                value=ticket_dwell,
                reason="released",
                cell=cell,
                organization=organization,
                lane=lane,
                observed_at=observed_at,
            ),
        )
    )


async def emit_sweep_metrics(
    *,
    sink: AsyncMetricSink,
    cell: str,
    organization: UUID,
    lane: str,
    lease_expiry: int,
    poison_count: int,
    observed_at: datetime,
) -> None:
    await sink.emit(
        (
            _point(
                name="lease_expiry",
                value=lease_expiry,
                reason="lease_expired",
                cell=cell,
                organization=organization,
                lane=lane,
                observed_at=observed_at,
            ),
            _point(
                name="poison_count",
                value=poison_count,
                reason="poisoned",
                cell=cell,
                organization=organization,
                lane=lane,
                observed_at=observed_at,
            ),
        )
    )


async def emit_tick_metrics(
    *,
    sink: AsyncMetricSink,
    cell: str,
    organization: UUID,
    lane: str,
    tick_duration: float,
    tick_releases: int,
    observed_at: datetime,
) -> None:
    await sink.emit(
        (
            _point(
                name="tick_heartbeat",
                value=1,
                reason="heartbeat",
                cell=cell,
                organization=organization,
                lane=lane,
                observed_at=observed_at,
            ),
            _point(
                name="tick_duration",
                value=tick_duration,
                reason="duration",
                cell=cell,
                organization=organization,
                lane=lane,
                observed_at=observed_at,
            ),
            _point(
                name="tick_releases",
                value=tick_releases,
                reason="released",
                cell=cell,
                organization=organization,
                lane=lane,
                observed_at=observed_at,
            ),
        )
    )


async def emit_admission_metrics(
    *,
    sink: AsyncMetricSink,
    cell: str,
    organization: UUID,
    lane: str,
    outcome: str,
    observed_at: datetime,
) -> None:
    """One admission decision (admitted/rejected/deferred) for one envelope.

    ``organization`` is the envelope's tenant org id, or
    :data:`task_outbox.contracts.GLOBAL_WORK_ORGANIZATION_ID` for a
    GLOBAL-scoped envelope — both are valid UUIDs, so the existing
    :class:`MetricDimensions` schema applies unchanged.
    """
    await sink.emit(
        (
            _point(
                name="admission_outcome",
                value=1,
                reason=outcome,
                cell=cell,
                organization=organization,
                lane=lane,
                observed_at=observed_at,
            ),
        )
    )


async def emit_ready_envelope_published(
    *,
    sink: AsyncMetricSink,
    cell: str,
    organization: UUID,
    lane: str,
    observed_at: datetime,
) -> None:
    await sink.emit(
        (
            _point(
                name="ready_envelope_published",
                value=1,
                reason="published",
                cell=cell,
                organization=organization,
                lane=lane,
                observed_at=observed_at,
            ),
        )
    )


async def emit_global_ops_metrics(
    *,
    sink: AsyncMetricSink,
    cell: str,
    organization: UUID,
    lane: str,
    not_allowlisted: int,
    observed_at: datetime,
) -> None:
    """Count of due GlobalOpsWork rows left pending by the release-time allowlist re-check."""
    await sink.emit(
        (
            _point(
                name="global_work_not_allowlisted",
                value=not_allowlisted,
                reason="not_allowlisted",
                cell=cell,
                organization=organization,
                lane=lane,
                observed_at=observed_at,
            ),
        )
    )


_SHARD_HEARTBEAT_METRIC_NAMES = frozenset({"fanout_shard_heartbeat", "backstop_shard_heartbeat"})


async def emit_shard_heartbeat(
    *,
    sink: AsyncMetricSink,
    cell: str,
    organization: UUID,
    lane: str,
    name: str,
    observed_at: datetime,
) -> None:
    if name not in _SHARD_HEARTBEAT_METRIC_NAMES:
        raise ValueError(f"unsupported shard heartbeat metric: {name!r}")
    await sink.emit(
        (
            _point(
                name=name,
                value=1,
                reason="heartbeat",
                cell=cell,
                organization=organization,
                lane=lane,
                observed_at=observed_at,
            ),
        )
    )


class AlarmState(str, Enum):
    OK = "ok"
    ALARM = "alarm"


@dataclass(frozen=True, slots=True)
class AlarmSpec:
    name: str
    threshold_seconds: float
    missing_data_breaches: bool


@dataclass(frozen=True, slots=True)
class AlarmEvaluation:
    spec: AlarmSpec
    state: AlarmState
    reason: str
    elapsed_seconds: float | None


NO_TICK_ALARM = AlarmSpec("task_outbox_no_tick", 60.0, True)
DUE_WITHOUT_RELEASE_ALARM = AlarmSpec("task_outbox_due_without_release", 300.0, True)


def evaluate_async_alarms(
    *,
    now: datetime,
    last_tick_at: datetime | None,
    due_count: int,
    due_since: datetime | None,
    last_release_at: datetime | None,
) -> dict[str, AlarmEvaluation]:
    _aware(now, field="now")
    if isinstance(due_count, bool) or not isinstance(due_count, int) or due_count < 0:
        raise ValueError("due_count must be a nonnegative integer")

    if last_tick_at is None:
        tick = AlarmEvaluation(NO_TICK_ALARM, AlarmState.ALARM, "missing_tick", None)
    else:
        elapsed = (now - _aware(last_tick_at, field="last_tick_at")).total_seconds()
        tick = AlarmEvaluation(
            NO_TICK_ALARM,
            AlarmState.ALARM if elapsed >= NO_TICK_ALARM.threshold_seconds else AlarmState.OK,
            "tick_stale" if elapsed >= NO_TICK_ALARM.threshold_seconds else "tick_current",
            elapsed,
        )

    if due_count == 0:
        due = AlarmEvaluation(DUE_WITHOUT_RELEASE_ALARM, AlarmState.OK, "no_due_rows", None)
    elif due_since is None:
        due = AlarmEvaluation(
            DUE_WITHOUT_RELEASE_ALARM,
            AlarmState.ALARM,
            "missing_due_age",
            None,
        )
    else:
        reference = _aware(due_since, field="due_since")
        if last_release_at is not None:
            reference = max(reference, _aware(last_release_at, field="last_release_at"))
        elapsed = (now - reference).total_seconds()
        breached = elapsed >= DUE_WITHOUT_RELEASE_ALARM.threshold_seconds
        due = AlarmEvaluation(
            DUE_WITHOUT_RELEASE_ALARM,
            AlarmState.ALARM if breached else AlarmState.OK,
            "due_without_release" if breached else "release_recent_or_due_young",
            elapsed,
        )
    return {tick.spec.name: tick, due.spec.name: due}


@dataclass(frozen=True, slots=True)
class CellAggregate:
    """A content-free cell summary safe for cross-cell federation."""

    cell: str
    pending: float
    released: float
    running: float
    oldest_pending_age: float
    release_skips: float
    ticket_dwell: float
    lease_expiry: float
    poison_count: float
    tick_heartbeat: float
    tick_duration: float
    tick_releases: float
    observed_at: datetime
    # Every name in ASYNC_METRIC_NAMES must have a field here: __post_init__,
    # from_metric_points and aggregate_cells all iterate that tuple by name,
    # so a missing field is an AttributeError/TypeError on construction.
    admission_outcome: float = 0.0
    global_work_not_allowlisted: float = 0.0
    ready_envelope_published: float = 0.0
    backstop_shard_heartbeat: float = 0.0
    fanout_shard_heartbeat: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "cell", _required_text(self.cell, field="cell"))
        for name in ASYNC_METRIC_NAMES:
            object.__setattr__(self, name, _finite_nonnegative(getattr(self, name), field=name))
        _aware(self.observed_at, field="observed_at")

    @classmethod
    def from_metric_points(cls, cell: str, points: Sequence[MetricPoint]) -> "CellAggregate":
        selected = [point for point in points if point.dimensions.cell == cell]
        if not selected:
            raise ValueError(f"no metric points for cell {cell}")
        values = {name: 0.0 for name in ASYNC_METRIC_NAMES}
        for point in selected:
            if point.name in _MAX_METRICS:
                values[point.name] = max(values[point.name], point.value)
            else:
                values[point.name] += point.value
        return cls(
            cell=cell,
            observed_at=max(point.timestamp for point in selected),
            **values,
        )


@dataclass(frozen=True, slots=True)
class CrossCellAggregate:
    cell_count: int
    pending: float
    released: float
    running: float
    oldest_pending_age: float
    release_skips: float
    ticket_dwell: float
    lease_expiry: float
    poison_count: float
    tick_heartbeat: float
    tick_duration: float
    tick_releases: float
    observed_at: datetime
    # Same ASYNC_METRIC_NAMES completeness requirement as CellAggregate above.
    admission_outcome: float = 0.0
    global_work_not_allowlisted: float = 0.0
    ready_envelope_published: float = 0.0
    backstop_shard_heartbeat: float = 0.0
    fanout_shard_heartbeat: float = 0.0


def aggregate_cells(cells: Sequence[CellAggregate]) -> CrossCellAggregate:
    values = tuple(cells)
    if not values:
        raise ValueError("at least one cell aggregate is required")
    if not all(isinstance(value, CellAggregate) for value in values):
        raise TypeError("cells must contain only CellAggregate values")
    if len({value.cell for value in values}) != len(values):
        raise ValueError("cell aggregates must have unique cell names")
    totals = {
        name: (
            max(getattr(value, name) for value in values)
            if name in _MAX_METRICS
            else sum(getattr(value, name) for value in values)
        )
        for name in ASYNC_METRIC_NAMES
    }
    return CrossCellAggregate(
        cell_count=len(values),
        observed_at=max(value.observed_at for value in values),
        **totals,
    )
