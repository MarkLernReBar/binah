"""Weekly platform reads, stored and read back for one organization only.

Dreaming needs "what did one organization's people actually do last week, against
what target". It must not import the surface that computes that (a capacity
projection, a cadence plan, a workload forecast), so that surface stores its
weekly totals here and dreaming reads them.

What the reader guarantees:

* **One organization.** The query is filtered by organization id; a row from
  another organization is never returned, and a caller cannot ask for "all".
* **Whole weeks only.** The window is the ``weeks`` complete Monday-to-Sunday
  weeks ending before ``as_of``. A partial week is not comparable and is not
  read.
* **No silent dropping.** A stored row that violates the read contract raises,
  naming the read, instead of disappearing from a pattern.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import Any

from .dreaming_config import DEFAULT_WINDOW_WEEKS
from .dreaming_observation import OBSERVATION_TYPES, PeriodRead
from .models import ObservationPeriodRead

READ_WINDOW_WEEKS = DEFAULT_WINDOW_WEEKS
WEEK_DAYS = 7


def _organization_uuid(organization_id: Any) -> uuid.UUID:
    try:
        return uuid.UUID(str(organization_id))
    except (TypeError, ValueError) as exc:
        raise ValueError("a period read needs a real organization id") from exc


def _manager(using: str | None) -> Any:
    manager = ObservationPeriodRead.objects
    return manager.using(using) if using else manager


def week_window(as_of: date, *, weeks: int = READ_WINDOW_WEEKS) -> tuple[tuple[date, date], ...]:
    """The complete weeks read on night ``as_of``, oldest first.

    The window ends on the Sunday before ``as_of`` so the night never compares a
    week that is still running.
    """

    if not isinstance(as_of, date):
        raise ValueError("as_of must be a date")
    if weeks < 1:
        raise ValueError("weeks must be at least 1")
    last_end = as_of - timedelta(days=as_of.weekday() + 1)
    starts = sorted(
        last_end - timedelta(days=WEEK_DAYS - 1) - timedelta(weeks=index)
        for index in range(weeks)
    )
    return tuple((start, start + timedelta(days=WEEK_DAYS - 1)) for start in starts)


def load_period_reads(
    organization_id: Any,
    as_of: date,
    *,
    weeks: int = READ_WINDOW_WEEKS,
    using: str | None = None,
) -> list[PeriodRead]:
    """One organization's cited weekly reads, oldest first, for the finished weeks."""

    identity = _organization_uuid(organization_id)
    windows = week_window(as_of, weeks=weeks)
    rows = (
        _manager(using)
        .filter(
            organization_id=identity,
            period_start__gte=windows[0][0],
            period_end__lte=windows[-1][1],
        )
        .order_by("period_start", "observation_type", "surface")
    )
    return [_read_from_row(row) for row in rows]


def _read_from_row(row: ObservationPeriodRead) -> PeriodRead:
    try:
        return PeriodRead(
            read_id=str(row.read_id),
            organization_id=str(row.organization_id),
            observation_type=str(row.observation_type),
            surface=str(row.surface),
            population_id=str(row.population_id),
            population_size=int(row.population_size),
            measured_count=int(row.measured_count),
            period_start=row.period_start,
            period_end=row.period_end,
            actual=float(row.actual),
            target=float(row.target),
            outage=bool(row.outage),
            measured_at=row.measured_at,
        )
    except ValueError as exc:
        raise ValueError(f"stored period read {row.read_id!r} is not usable: {exc}") from exc


def record_period_read(
    *,
    organization_id: Any,
    observation_type: str,
    surface: str,
    population_id: str,
    population_size: int,
    measured_count: int,
    period_start: date,
    period_end: date,
    actual: float,
    target: float,
    measured_at: datetime,
    outage: bool = False,
    read_id: str = "",
    using: str | None = None,
) -> ObservationPeriodRead:
    """Store one week's totals, validating them exactly as the reader will.

    ``read_id`` defaults to a stable string derived from the week and population,
    so re-storing the same week updates the same cited read.
    """

    identity = _organization_uuid(organization_id)
    if observation_type not in OBSERVATION_TYPES:
        raise ValueError(f"unknown observation type {observation_type!r}")
    stable_id = str(read_id or "").strip() or (
        f"{observation_type}:{surface}:{population_id}:{period_start.isoformat()}"
    )
    # The contract validates the values before they are written.
    PeriodRead(
        read_id=stable_id,
        organization_id=str(identity),
        observation_type=observation_type,
        surface=surface,
        population_id=population_id,
        population_size=int(population_size),
        measured_count=int(measured_count),
        period_start=period_start,
        period_end=period_end,
        actual=float(actual),
        target=float(target),
        outage=bool(outage),
        measured_at=measured_at,
    )
    manager = _manager(using)
    row = manager.filter(
        organization_id=identity,
        observation_type=observation_type,
        surface=surface,
        population_id=population_id,
        period_start=period_start,
    ).first()
    if row is None:
        row = ObservationPeriodRead(
            organization_id=identity,
            observation_type=observation_type,
            surface=surface,
            population_id=population_id,
            period_start=period_start,
        )
    row.period_end = period_end
    row.population_size = int(population_size)
    row.measured_count = int(measured_count)
    row.actual = float(actual)
    row.target = float(target)
    row.outage = bool(outage)
    row.measured_at = measured_at
    row.read_id = stable_id
    if using:
        row.save(using=using)
    else:
        row.save()
    return row


def forget_period_reads(organization_id: Any, *, before: date, using: str | None = None) -> int:
    """Delete reads that end before ``before``. Returns how many rows went."""

    identity = _organization_uuid(organization_id)
    manager = _manager(using)
    deleted, _detail = manager.filter(
        organization_id=identity, period_end__lt=before
    ).delete()
    return int(deleted)


def population_id_for(members: Iterable[str]) -> str:
    """A stable identity for a set of people, so a changed roster reads as a changed population."""

    import hashlib

    names = sorted({str(member).strip() for member in members if str(member).strip()})
    digest = hashlib.sha256("\n".join(names).encode("utf-8")).hexdigest()
    return f"people-{digest[:16]}"


__all__ = [
    "READ_WINDOW_WEEKS",
    "WEEK_DAYS",
    "forget_period_reads",
    "load_period_reads",
    "population_id_for",
    "record_period_read",
    "week_window",
]
