"""``PeriodicCadence``: a declarative shape for recurring schedules.

Zero-adopter platform primitive (Asana 1217090612712832, PRs 3.1-3.3). Nothing in
the repo constructs one of these yet -- adopting the three existing
``ScheduleFamily`` registrations (``analytics``, ``approval_scheduling``,
``sequences``) is explicitly next-wave (3.4-3.6). This module exists so that wave
can re-express those three cadences (plus the ones with no precedent yet) against
one shared, tested shape instead of three hand-rolled ``hashlib.sha256(...)``
call sites that could each drift independently.

Concepts only, reasoned independently against three real ``ScheduleFamily``
registrations already in this repo -- ``backend/analytics/schedule_families.py``,
``backend/approval_scheduling/schedule_families.py``,
``backend/sequences/schedule_families.py`` -- never against the closed/on-hold
design in PR #226.

What this module does NOT do
-----------------------------
Cadence, in every existing ``ScheduleFamily`` registration, is not a declared
field consulted by the fan-out itself -- it is enforced entirely by
``build_request_hash`` under the ``taskout_unique_org_request`` unique
constraint: a repeated hash returns the pre-existing row rather than admitting a
second one. ``PeriodicCadence`` does not change that mechanism or reach into
``task_outbox.schedule_registry`` at all; it only standardizes *how a family
author computes the two functions of "now" that hash and gate depend on* --
``period_key`` (what the hash keys on) and ``is_due`` (whether "now" is
admissible at all) -- so that seven cadence shapes collapse into one tested
primitive instead of seven independent ``hashlib.sha256`` call sites.

Two shapes that are easy to get backwards
------------------------------------------
"Hourly-at-offset" (``approval_scheduling``'s precedent: ``hour >= 3``, hash
keys on the hour, up to 21 admissions/day) and "daily-at-hour" (no precedent
registered yet: exactly one admission/day, in the bucket containing a specific
hour) look similar in prose -- both gate on "has the clock passed some hour
offset yet today" -- but they differ in exactly one axis: *which period the
request hash keys on*. Key the hash on the HOUR and the offset gate becomes
"fires every hour from the offset to day's end" (repeat admissions, because
every distinct hour after the offset hashes differently). Key the SAME gate on
the DAY and it becomes "fires once per day, at or after the offset" (a single
admission, because every tick on or after the offset that same day hashes
identically and collapses onto the same durable row). Same due-window logic,
different ``hash_period`` -- so this module expresses the distinction as one
enum value (``DueWindow.OFFSET_THRESHOLD``) crossed with ``HashPeriod``, and
provides two differently-named classmethods (:meth:`PeriodicCadence.
hourly_from_offset` / :meth:`PeriodicCadence.daily_at_hour`) so a family author
picks a shape by name rather than by assembling the low-level fields and
risking exactly this mix-up.

A third shape needs its own ``HashPeriod`` member, not a reuse of an existing one
------------------------------------------------------------------------------
"Weekly-at" (:meth:`PeriodicCadence.weekly_at`: fires once per ISO calendar
week, on a specific day-of-week, at or after an hour offset) cannot be
expressed by crossing the existing ``HOUR``/``DAY`` members with
``DueWindow.OFFSET_THRESHOLD`` -- neither one has any notion of *day of the
week*, only *hour of the day*. ``HashPeriod.WEEK`` adds that missing gating
axis (a new ``day_of_week`` field, checked in :meth:`is_due` alongside the
existing hour check) and keys the request hash on the ISO calendar week
(``period_key``) so every admissible tick that week collapses onto the same
durable row, the same way ``DAY`` already does within a day.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping

#: A day, in seconds. ``PeriodicCadence`` reasons about cadence entirely in
#: terms of a UTC calendar day, mirroring every existing exemplar
#: (``timezone.now()`` is UTC-aware whenever ``USE_TZ`` is on, independent of
#: ``TIME_ZONE`` -- see ``approval_scheduling/schedule_families.py``).
SECONDS_PER_DAY = 86_400
SECONDS_PER_HOUR = 3_600
SECONDS_PER_WEEK = 7 * SECONDS_PER_DAY


class HashPeriod(enum.Enum):
    """Which period a ``PeriodicCadence``'s request hash keys on.

    This is the axis that turns one offset-threshold due-window into two
    different cadence shapes -- see the module docstring.
    """

    #: A fixed-width epoch-bucket ordinal (``timestamp // bucket_seconds``).
    #: Requires an explicit ``bucket_seconds``. Matches
    #: ``sequences/schedule_families.py``'s ``candidate // CONTENT_PROPOSAL_BUCKET_SECONDS``.
    BUCKET = "bucket"
    #: An ``%Y-%m-%dT%H`` hour-bucket string. Fixed width: one hour. Matches
    #: ``approval_scheduling/schedule_families.py``'s ``candidate.strftime("%Y-%m-%dT%H")``.
    HOUR = "hour"
    #: An ISO calendar date string. Fixed width: one day. Matches
    #: ``analytics/schedule_families.py``'s ``candidate.isoformat()``.
    DAY = "day"
    #: An ISO calendar week string. Fixed width: one week. Matches a
    #: Monday-anchored ISO calendar week.
    WEEK = "week"

    @property
    def fixed_seconds(self) -> int | None:
        """The implied bucket width, or ``None`` for :attr:`BUCKET` (caller-supplied)."""

        if self is HashPeriod.HOUR:
            return SECONDS_PER_HOUR
        if self is HashPeriod.DAY:
            return SECONDS_PER_DAY
        if self is HashPeriod.WEEK:
            return SECONDS_PER_WEEK
        return None


class DueWindow(enum.Enum):
    """Whether a candidate tick is admissible unconditionally or gated by an offset."""

    #: No gating -- every tick is due. Matches ``analytics``' and
    #: ``sequences``' pure fan-out families.
    ALWAYS = "always"
    #: Due once the tick's hour-of-day is at or after ``hour_offset``. Combined
    #: with ``HashPeriod.HOUR`` this repeats every hour until midnight resets
    #: it; combined with ``HashPeriod.DAY`` it collapses to one admission per
    #: day. See the module docstring.
    OFFSET_THRESHOLD = "offset_threshold"


@dataclass(frozen=True, slots=True)
class PeriodicCadence:
    """The bucket tiling, due-window shape, offset, and hash period for one family.

    Deliberately does NOT declare ``admissions_per_period`` as a field -- see
    :attr:`admissions_per_period`, a derived property computed from the other
    fields so it can never drift out of sync with the admission logic those
    fields actually describe.

    Construct via one of the named classmethods
    (:meth:`fixed_bucket`, :meth:`daily`, :meth:`hourly_from_offset`,
    :meth:`daily_at_hour`, :meth:`weekly_at`) rather than the raw fields
    directly where possible -- the names alone make the offset-threshold
    shapes impossible to confuse.
    """

    hash_period: HashPeriod
    due_window: DueWindow = DueWindow.ALWAYS
    hour_offset: int | None = None
    #: Required -- and only meaningful -- with ``HashPeriod.WEEK``. ISO weekday
    #: numbering: Monday=1 .. Sunday=7.
    day_of_week: int | None = None
    #: Required (and only meaningful) when ``hash_period is HashPeriod.BUCKET``.
    #: Implied automatically for ``HOUR`` (3600) and ``DAY`` (86400) -- passing
    #: an explicit value for those raises, so the field can never silently
    #: disagree with the hash period it is paired with.
    bucket_seconds: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.hash_period, HashPeriod):
            raise TypeError("PeriodicCadence.hash_period must be a HashPeriod")
        if not isinstance(self.due_window, DueWindow):
            raise TypeError("PeriodicCadence.due_window must be a DueWindow")

        implied = self.hash_period.fixed_seconds
        if implied is None:
            # HashPeriod.BUCKET: bucket_seconds is caller-supplied and load-bearing.
            if (
                not isinstance(self.bucket_seconds, int)
                or isinstance(self.bucket_seconds, bool)
                or self.bucket_seconds <= 0
            ):
                raise ValueError(
                    "PeriodicCadence(hash_period=HashPeriod.BUCKET) requires a positive "
                    "integer bucket_seconds"
                )
            if SECONDS_PER_DAY % self.bucket_seconds != 0:
                raise ValueError(
                    "bucket_seconds must evenly tile a day (86400 seconds) so "
                    "admissions_per_day is an exact integer, not an estimate"
                )
            if self.due_window is DueWindow.OFFSET_THRESHOLD:
                raise ValueError(
                    "DueWindow.OFFSET_THRESHOLD requires HashPeriod.HOUR, HashPeriod.DAY, or "
                    "HashPeriod.WEEK -- an hour-of-day offset gate does not have a well-defined "
                    "meaning against an arbitrary-width epoch bucket. Use HashPeriod.HOUR "
                    "(repeats every hour from the offset), HashPeriod.DAY (fires once per day "
                    "at the offset), or HashPeriod.WEEK (fires once per ISO week at the offset)."
                )
        else:
            # HashPeriod.HOUR or HashPeriod.DAY: the width is implied, not chosen.
            if self.bucket_seconds is not None:
                raise ValueError(
                    f"bucket_seconds is implied by hash_period={self.hash_period.value!r} "
                    f"({implied}s) and must not be set explicitly -- passing both invites "
                    "the two to silently disagree"
                )
            object.__setattr__(self, "bucket_seconds", implied)

        if self.due_window is DueWindow.OFFSET_THRESHOLD:
            if (
                not isinstance(self.hour_offset, int)
                or isinstance(self.hour_offset, bool)
                or not (0 <= self.hour_offset <= 23)
            ):
                raise ValueError(
                    "DueWindow.OFFSET_THRESHOLD requires an integer hour_offset in 0..23"
                )
        elif self.hour_offset is not None:
            raise ValueError("hour_offset is only meaningful with DueWindow.OFFSET_THRESHOLD")

        if self.hash_period is HashPeriod.WEEK:
            if self.due_window is not DueWindow.OFFSET_THRESHOLD:
                raise ValueError("HashPeriod.WEEK requires DueWindow.OFFSET_THRESHOLD")
            if (
                not isinstance(self.day_of_week, int)
                or isinstance(self.day_of_week, bool)
                or not (1 <= self.day_of_week <= 7)
            ):
                raise ValueError(
                    "HashPeriod.WEEK requires an integer day_of_week in 1..7 "
                    "(ISO weekday, Monday=1..Sunday=7)"
                )
        elif self.day_of_week is not None:
            raise ValueError("day_of_week is only meaningful with HashPeriod.WEEK")

    # ------------------------------------------------------------------
    # Named constructors -- pick a shape by name, not by assembling fields.
    # ------------------------------------------------------------------

    @classmethod
    def fixed_bucket(cls, bucket_seconds: int) -> "PeriodicCadence":
        """Pure fan-out, tiled into fixed-width buckets, no offset gating.

        Covers the 2-minute, 5-minute, 15-minute, 30-minute, and 6-hourly
        census shapes -- same shape, different width. Matches
        ``sequences/schedule_families.py``'s 900-second bucket.
        """

        return cls(
            hash_period=HashPeriod.BUCKET,
            due_window=DueWindow.ALWAYS,
            bucket_seconds=bucket_seconds,
        )

    @classmethod
    def daily(cls) -> "PeriodicCadence":
        """Pure fan-out, one admission per UTC day, no offset gating.

        Matches ``analytics/schedule_families.py``'s date-keyed hash.
        """

        return cls(hash_period=HashPeriod.DAY, due_window=DueWindow.ALWAYS)

    @classmethod
    def hourly_from_offset(cls, hour_offset: int) -> "PeriodicCadence":
        """Fires every hourly bucket from ``hour_offset`` through the day's end.

        Up to ``24 - hour_offset`` admissions per day; resets at midnight
        because the next day's hour counter restarts at 0. Matches
        ``approval_scheduling/schedule_families.py``'s ``hour >= 3`` gate.
        Contrast :meth:`daily_at_hour`, which fires only ONCE per day.
        """

        return cls(
            hash_period=HashPeriod.HOUR,
            due_window=DueWindow.OFFSET_THRESHOLD,
            hour_offset=hour_offset,
        )

    @classmethod
    def daily_at_hour(cls, hour_offset: int) -> "PeriodicCadence":
        """Fires exactly ONCE per day, in the bucket containing ``hour_offset``.

        Every tick at or after ``hour_offset`` that same UTC day hashes to the
        identical day-keyed period and collapses onto the one admission
        already made -- so this is robust to an outage that covers the exact
        offset hour (the next tick that day still admits), unlike a bare
        ``hour == offset`` check would be. Contrast :meth:`hourly_from_offset`,
        which fires on EVERY hourly bucket from the offset onward.
        """

        return cls(
            hash_period=HashPeriod.DAY,
            due_window=DueWindow.OFFSET_THRESHOLD,
            hour_offset=hour_offset,
        )

    @classmethod
    def weekly_at(cls, day_of_week: int, hour_offset: int) -> "PeriodicCadence":
        """Fires exactly ONCE per ISO calendar week, on ``day_of_week`` at or after ``hour_offset``.

        ``day_of_week`` uses ISO weekday numbering (Monday=1 .. Sunday=7) --
        NOT Celery's crontab convention (Sunday=0 .. Saturday=6). Converting a
        ``crontab(day_of_week=N)`` value: they agree only for Monday (1 in
        both). Every other day differs by this offset.

        Every admissible tick in the matching ISO week collapses onto the same
        hash key -- period_key() -- so this is robust to an outage covering
        the exact offset instant, the same way daily_at_hour is robust within
        a day. Contrast weekly_at with reusing daily_at_hour, which would fire
        every day, not once a week.
        """

        return cls(
            hash_period=HashPeriod.WEEK,
            due_window=DueWindow.OFFSET_THRESHOLD,
            hour_offset=hour_offset,
            day_of_week=day_of_week,
        )

    # ------------------------------------------------------------------
    # Derived behavior
    # ------------------------------------------------------------------

    @property
    def admissions_per_period(self) -> int:
        """Admissions per organization per matching period -- a day for
        ``BUCKET``/``HOUR``/``DAY``, a week for ``WEEK`` -- DERIVED from the
        other fields.

        Deliberately not a separately-declared field: computing it from
        ``bucket_seconds``/``due_window``/``hour_offset`` is what makes it
        impossible for this number to drift out of sync with what
        :meth:`is_due` and :meth:`period_key` actually do.
        """

        if self.due_window is DueWindow.ALWAYS:
            return SECONDS_PER_DAY // self.bucket_seconds
        # OFFSET_THRESHOLD: only HOUR, DAY, or WEEK hash_period reaches here
        # (enforced in __post_init__).
        if self.hash_period is HashPeriod.HOUR:
            return 24 - self.hour_offset
        return 1

    def is_due(self, at: datetime) -> bool:
        """The due-window gate: is ``at`` admissible at all?

        ``at`` must be timezone-aware (mirrors ``approval_scheduling/
        schedule_families.py``'s reliance on ``timezone.now()`` being
        UTC-aware whenever ``USE_TZ`` is on).
        """

        _require_aware(at)
        if self.due_window is DueWindow.ALWAYS:
            return True
        if self.hash_period is HashPeriod.WEEK:
            return at.isoweekday() == self.day_of_week and at.hour >= self.hour_offset
        return at.hour >= self.hour_offset

    def bucket_ordinal(self, at: datetime) -> int:
        """The raw epoch-bucket ordinal. Only defined for ``HashPeriod.BUCKET``."""

        if self.hash_period is not HashPeriod.BUCKET:
            raise ValueError("bucket_ordinal is only defined for HashPeriod.BUCKET")
        _require_aware(at)
        return int(at.timestamp()) // self.bucket_seconds

    def period_key(self, at: datetime) -> str:
        """The value this cadence's request hash keys on -- the cadence mechanism itself.

        Stable for every ``at`` within the same period, and different for
        every adjacent period -- see
        ``tests/test_periodic_cadence.py::test_admits_exactly_once_per_bucket``
        (also exercised by
        ``CadenceContractTestCase.assert_admits_exactly_once_per_bucket``).
        """

        _require_aware(at)
        if self.hash_period is HashPeriod.HOUR:
            return at.strftime("%Y-%m-%dT%H")
        if self.hash_period is HashPeriod.DAY:
            return at.date().isoformat()
        if self.hash_period is HashPeriod.WEEK:
            iso = at.isocalendar()
            return f"{iso.year}-W{iso.week:02d}"
        return str(self.bucket_ordinal(at))


def _require_aware(at: datetime) -> None:
    if at.tzinfo is None or at.tzinfo.utcoffset(at) is None:
        raise ValueError("PeriodicCadence requires a timezone-aware datetime")


def assert_payload_invariant(
    payload_fn: Callable[[datetime], Mapping[str, Any]],
    *,
    sample_ats: Iterable[datetime],
) -> None:
    """Guarantee a family's payload does not vary across ``sample_ats``.

    ``payload_fn`` is a family author's ``build_payload`` partially applied to
    one organization/candidate -- e.g. ``lambda at: build_payload(org,
    candidate_from(at))``. Mirrors why ``analytics``', ``approval_scheduling``'s
    and ``sequences``' existing families all keep their payload constant per
    organization: only the request hash may carry bucket identity, because
    ``enqueue_work``'s collision path
    (``_existing_or_collision``/``RequestHashCollisionError``) raises -- and
    aborts the whole fan-out shard -- the moment two admissions for the same
    hash disagree on payload. Raises ``ValueError`` naming the first
    disagreement; does nothing (and proves nothing) if ``sample_ats`` yields
    fewer than two instants.
    """

    samples = list(sample_ats)
    if len(samples) < 2:
        raise ValueError("assert_payload_invariant requires at least two sample instants")
    baseline_at = samples[0]
    baseline = payload_fn(baseline_at)
    for at in samples[1:]:
        candidate_payload = payload_fn(at)
        if candidate_payload != baseline:
            raise ValueError(
                f"payload varies with the bucket: build_payload({baseline_at!r}) == "
                f"{baseline!r} but build_payload({at!r}) == {candidate_payload!r}. Only "
                "the request hash may carry bucket identity -- a varying payload makes a "
                "hash replay raise RequestHashCollisionError and abort the fan-out shard."
            )
