"""``BoundedSweep``: a row-iterating sweep bounded by its own lane's lease.

Zero-adopter platform primitive (Asana 1217090612712832, PRs 3.1-3.3), companion
to :mod:`task_outbox.periodic_cadence`. Deliberately a SEPARATE class/module: a
pure fan-out family (``PeriodicCadence`` alone) never iterates rows and must
never be forced to declare a per-row budget. Only a row-iterating family (a
hypothetical adopter that scans, say, enrollments or jobs inside one scheduled
tick) needs this.

Reasoned independently against two real precedents in this repo -- never against
the closed/on-hold design in PR #226:

* ``approval_scheduling/services.py``'s ``PreGenerationService`` (a WATERMARK
  exit: ``PreGenerationScanCursor``/``_write_scan_cursor`` advances
  ``last_enrolled_at`` for every row EXAMINED in a pass, regardless of whether
  creating a job for that row succeeded).
* ``sequences/proposal_scheduling.py``'s ``content_proposal_candidates`` (a
  PREDICATE exit: no watermark at all, an ``Exists()`` exclusion is what
  guarantees convergence, and the keyset cursor is a paging-efficiency
  optimization, not the correctness mechanism).

Import boundary (enforced by ``tests/test_periodic_cadence.py``'s
``test_import_boundary_guard_rejects_a_third_import``-style guard, mirrored
here in ``tests/test_bounded_sweep.py``): this module imports exactly
``LANE_LEASE_SECONDS`` from ``task_outbox.celery`` and ``WorkLane`` from
``task_outbox.contracts``, and nothing else from ``task_outbox``.
"""

from __future__ import annotations

import enum
import time
from dataclasses import dataclass
from typing import Any, Callable, ClassVar, Sequence, TypeAlias

from django.db.models.functions import Coalesce

from task_outbox.celery import LANE_LEASE_SECONDS
from task_outbox.contracts import WorkLane

#: Assumed worst-case processing time, in seconds, for ONE row inside a bounded
#: sweep pass. A HEURISTIC divisor, not a measured duration -- see
#: :func:`derive_row_limit_from_lane` for exactly what it does and does not
#: protect.
ASSUMED_MAX_SECONDS_PER_ROW = 1.0

#: Fraction of a lane's lease a sweep's wall-clock budget may consume, leaving
#: headroom for claim/commit overhead and anything else sharing the same
#: lease. Mirrors ``sequences/proposal_scheduling.py``'s
#: ``DEFAULT_CONTENT_PROPOSAL_BUDGET_SECONDS = 300`` -- explicitly documented
#: there as half of ``BEAT_FANOUT``'s 600-second lease.
DEFAULT_LEASE_BUDGET_FRACTION = 0.5

#: Read-batch size for one ``fetch_page`` call. Independent of the row-count
#: ceiling on purpose, same reasoning as
#: ``approval_scheduling/services.py``'s ``PRE_GENERATION_SCAN_PAGE_SIZE``: the
#: bound protects created/examined work, not how many already-handled rows the
#: scan is allowed to page past to reach it.
DEFAULT_PAGE_SIZE = 500


def _unknown_lane_message(lane: str) -> str:
    return (
        f"unknown work lane {lane!r}; not present in LANE_LEASE_SECONDS "
        f"(valid lanes: {sorted(WorkLane.values)})"
    )


def derive_row_limit_from_lane(
    lane: str,
    *,
    assumed_max_seconds_per_row: float = ASSUMED_MAX_SECONDS_PER_ROW,
) -> int:
    """Derive a per-pass row-count ceiling from ``LANE_LEASE_SECONDS[lane]``.

    This is a HEURISTIC upper bound, not a guarantee. It divides the lane's
    declared lease by an assumed worst-case per-row processing time so a
    caller has *some* finite ceiling to size a page at -- before the ACTUAL
    protection, the wall-clock budget enforced inside :meth:`BoundedSweep.run`
    (see :func:`derive_wall_clock_budget_seconds`), ever gets a chance to
    fire. A caller whose rows are slower than ``assumed_max_seconds_per_row``
    is NOT protected by this number alone; it is protected by the wall-clock
    budget, which is sized independently from the same lease and always fires
    before the lease itself can expire. Treat this row limit as a
    page-sizing convenience, never as the safety mechanism -- the raw limit is
    never something a caller may simply pass in (see
    :class:`BoundedSweep.row_limit`, a derived property, not a constructor
    argument).
    """

    if lane not in LANE_LEASE_SECONDS:
        raise ValueError(_unknown_lane_message(lane))
    if assumed_max_seconds_per_row <= 0:
        raise ValueError("assumed_max_seconds_per_row must be positive")
    lease_seconds = LANE_LEASE_SECONDS[lane]
    return max(1, int(lease_seconds // assumed_max_seconds_per_row))


def derive_wall_clock_budget_seconds(
    lane: str,
    *,
    fraction: float = DEFAULT_LEASE_BUDGET_FRACTION,
) -> float:
    """Derive the wall-clock budget, in seconds, from ``LANE_LEASE_SECONDS[lane]``.

    This is the bound that actually protects the claim lease: ``BoundedSweep.
    run`` stops issuing new work once elapsed wall-clock time reaches this
    many seconds, always leaving ``(1 - fraction)`` of the lease as headroom
    for claim/commit overhead and anything else sharing it.
    """

    if lane not in LANE_LEASE_SECONDS:
        raise ValueError(_unknown_lane_message(lane))
    if not 0 < fraction <= 1:
        raise ValueError("fraction must be within (0, 1]")
    return LANE_LEASE_SECONDS[lane] * fraction


@dataclass(frozen=True, slots=True)
class ResumeKey:
    """A total (never-null) ordering + resume/pagination key.

    ``key_fn`` extracts the runtime ordering value from one row object (used
    to advance the in-memory/persisted cursor); ``primary_expression`` is the
    query-facing expression this key corresponds to, checked ONLY for shape at
    construction time -- ``BoundedSweep`` never executes a query itself.

    Nulls-first TOTAL ordering
    --------------------------
    A nullable ordering column sorts unpredictably (Postgres puts NULLs last on
    ASC) and a keyset seek cannot express a NULL boundary at all -- see the
    incident documented in ``sequences/proposal_scheduling.py``'s module
    docstring, where ordering on a raw nullable column silently dropped an
    entire cohort and then raised ``ValueError: Cannot use None as a query
    value`` inside the claiming task's open transaction. So this rejects a
    nullable ``primary_expression`` OUTRIGHT, at construction, rather than
    letting a family author discover it against a live queryset: declare
    ``primary_source_nullable=True`` when the raw column the expression reads
    from CAN be null, and construction then requires ``primary_expression`` to
    be a ``django.db.models.functions.Coalesce`` -- the idiom both real
    exemplars already use to make that column total (e.g.
    ``Coalesce("last_action_at", "enrolled_at")``).

    This check cannot see whether a caller declared
    ``primary_source_nullable=False`` on a column that actually can be null --
    it can only catch the caller who HAS acknowledged nullability but forgot
    to coalesce.
    """

    key_fn: Callable[[Any], Any]
    primary_expression: Any
    primary_source_nullable: bool = False

    def __post_init__(self) -> None:
        if not callable(self.key_fn):
            raise TypeError("ResumeKey.key_fn must be callable")
        if self.primary_source_nullable and not isinstance(self.primary_expression, Coalesce):
            raise ValueError(
                "ResumeKey.primary_expression is declared primary_source_nullable=True but "
                "is not a Coalesce(...); a nullable ordering key is not a total order and "
                "the keyset seek cannot express a NULL boundary. Wrap the nullable source "
                "column, e.g. Coalesce('last_action_at', 'enrolled_at')."
            )

    @classmethod
    def total(cls, *, key_fn: Callable[[Any], Any], expression: Any) -> "ResumeKey":
        """For a primary ordering source provably never null (e.g. an
        auto-assigned primary key or an ``auto_now_add`` timestamp)."""

        return cls(key_fn=key_fn, primary_expression=expression, primary_source_nullable=False)

    @classmethod
    def coalesced(cls, *, key_fn: Callable[[Any], Any], expression: Coalesce) -> "ResumeKey":
        """For a primary ordering source that CAN be null, already wrapped in
        ``Coalesce(...)`` to make it total."""

        return cls(key_fn=key_fn, primary_expression=expression, primary_source_nullable=True)


class ExitStrategyKind(enum.Enum):
    WATERMARK = "watermark"
    PREDICATE = "predicate"


@dataclass(frozen=True, slots=True)
class WatermarkExit:
    """Cursor advances via an EXAMINED-row callback, never a succeeded-row one.

    ``advance(row)`` is called by :meth:`BoundedSweep.run` for EVERY row the
    sweep selects -- independent of whether processing that row then succeeds
    -- mirroring ``approval_scheduling/services.py``'s
    ``PreGenerationService._write_scan_cursor``, whose ``last_enrolled_at`` is
    updated for every row examined in the pass regardless of whether creating
    a job for that row succeeded, so a failing cohort at or above the row
    limit still advances the cursor and does not starve the tail. The
    callback signature takes the row EXAMINED, not a separately-supplied
    constant, precisely so an adopter cannot wire "advance on success" by
    accident -- there is no success/failure outcome available to it at all.

    The value ``advance`` returns must be monotonically non-decreasing across
    the ordered rows of one pass; ``BoundedSweep`` cannot itself verify that
    (it runs no query), which is exactly why
    ``CadenceContractTestCase.assert_converges_under_arrivals`` exists -- to
    catch a broken ``advance`` behaviorally, under simulated arrival
    pressure.
    """

    kind: ClassVar[ExitStrategyKind] = ExitStrategyKind.WATERMARK
    advance: Callable[[Any], Any]

    def __post_init__(self) -> None:
        if not callable(self.advance):
            raise TypeError("WatermarkExit.advance must be callable")


@dataclass(frozen=True, slots=True)
class PredicateExit:
    """No watermark: rows leave the candidate set by no longer matching a filter.

    Mirrors ``sequences/proposal_scheduling.py``'s
    ``content_proposal_candidates``: an ``Exists()`` exclusion (or equivalent)
    is what guarantees convergence, not a field that advances. The resume
    cursor :class:`BoundedSweep` still threads through a predicate-exit sweep
    is a keyset PAGING OPTIMIZATION only, never the correctness mechanism.
    ``BoundedSweep`` has no way to verify a predicate exclusion actually
    exists in the adopter's query -- it never sees the query -- so declaring
    ``PredicateExit`` is the adopter's attestation that it does.
    """

    kind: ClassVar[ExitStrategyKind] = ExitStrategyKind.PREDICATE


ExitStrategy: TypeAlias = WatermarkExit | PredicateExit


@dataclass(frozen=True, slots=True)
class SweepReport:
    """Outcome of one :meth:`BoundedSweep.run` call.

    ``exhausted`` is true only when the pass reached the natural end of the
    ordered set (a fetch shorter than ``page_size``) WITHOUT being truncated
    first -- mirrors ``sequences/proposal_scheduling.py``'s ``exhausted =
    len(page) < CONTENT_PROPOSAL_PAGE_SIZE``.
    """

    examined: int
    processed: int
    truncated: bool
    truncation_reason: str
    exhausted: bool


@dataclass(frozen=True, slots=True)
class BoundedSweep:
    """A row-iterating sweep bounded by ``lane``'s own declared task lease.

    Storage-agnostic by design: :meth:`run` is handed plain callables
    (``fetch_page``/``read_cursor``/``write_cursor``/``clear_cursor``/
    ``process_row``) rather than a queryset, so this zero-adopter primitive is
    fully testable without wiring a real Django query -- a future adopter
    (3.4-3.6) supplies those callables backed by its own model/queryset.

    ``row_limit`` and ``wall_clock_budget_seconds`` are both DERIVED
    properties (see :func:`derive_row_limit_from_lane` /
    :func:`derive_wall_clock_budget_seconds`) -- never raw constructor
    arguments -- so a caller cannot hand-pick a limit divorced from the
    lane's own declared lease.
    """

    lane: str
    resume_key: ResumeKey
    exit_strategy: ExitStrategy
    page_size: int = DEFAULT_PAGE_SIZE
    assumed_max_seconds_per_row: float = ASSUMED_MAX_SECONDS_PER_ROW
    lease_budget_fraction: float = DEFAULT_LEASE_BUDGET_FRACTION

    def __post_init__(self) -> None:
        if self.lane not in LANE_LEASE_SECONDS:
            raise ValueError(_unknown_lane_message(self.lane))
        if not isinstance(self.resume_key, ResumeKey):
            raise TypeError("BoundedSweep.resume_key must be a ResumeKey")
        if not isinstance(self.exit_strategy, (WatermarkExit, PredicateExit)):
            raise TypeError("BoundedSweep.exit_strategy must be a WatermarkExit or PredicateExit")
        if (
            not isinstance(self.page_size, int)
            or isinstance(self.page_size, bool)
            or self.page_size <= 0
        ):
            raise ValueError("BoundedSweep.page_size must be a positive integer")

    @property
    def row_limit(self) -> int:
        """Per-pass row-count ceiling, derived from this lane's declared lease."""

        return derive_row_limit_from_lane(
            self.lane, assumed_max_seconds_per_row=self.assumed_max_seconds_per_row
        )

    @property
    def wall_clock_budget_seconds(self) -> float:
        """Wall-clock budget, in seconds, derived from this lane's declared lease."""

        return derive_wall_clock_budget_seconds(self.lane, fraction=self.lease_budget_fraction)

    def run(
        self,
        *,
        fetch_page: Callable[[Any], Sequence[Any]],
        read_cursor: Callable[[], Any],
        write_cursor: Callable[[Any], None],
        clear_cursor: Callable[[], None],
        process_row: Callable[[Any], bool],
        now: Callable[[], float] = time.monotonic,
    ) -> SweepReport:
        """Run one bounded pass.

        ``fetch_page(cursor)`` returns the next page ordered ascending by
        ``resume_key``, strictly after ``cursor`` (``None`` means "from the
        start"); a page shorter than ``page_size`` signals the natural end of
        the ordered set. ``process_row(row)`` performs the adopter's actual
        work and returns whether the row counted as PROCESSED (purely for
        ``SweepReport.processed``; it has no bearing on cursor advancement --
        see :class:`WatermarkExit`).

        Cursor lifecycle: read once at the start, written on any truncation,
        and CLEARED on exhaustion (never both) -- mirrors
        ``sequences/proposal_scheduling.py``'s ``exhausted = len(page) <
        CONTENT_PROPOSAL_PAGE_SIZE`` / ``approval_scheduling/services.py``'s
        "only exhaustion clears" cursor discipline. Unlike the historical
        ``approval_scheduling`` incident this primitive is deliberately built
        to prevent (60 rows created across 30 passes, 2 arrivals/pass at a
        limit of 2, all serviced rows were head arrivals, 0/10 tail rows ever
        reached -- root-caused to ONE truncation reason not persisting the
        cursor because it was wrongly assumed self-retiring), the cursor is
        written for EVERY truncation reason uniformly, never only some of
        them.
        """

        limit = self.row_limit
        budget = self.wall_clock_budget_seconds
        started = now()
        cursor = read_cursor()
        examined = 0
        processed = 0
        truncated = False
        truncation_reason = ""
        last_cursor = None

        while True:
            page = fetch_page(cursor)
            if not page:
                clear_cursor()
                return SweepReport(
                    examined=examined,
                    processed=processed,
                    truncated=False,
                    truncation_reason="",
                    exhausted=True,
                )

            stopped_early = False
            for row in page:
                if examined >= limit:
                    truncated, truncation_reason, stopped_early = True, "row_limit", True
                    break
                # MINIMUM FORWARD PROGRESS: never truncate on the wall clock
                # before examining at least one row in this pass -- mirrors
                # approval_scheduling/services.py's `scanned_this_pass > 0`
                # guard, without which the budget could fire on the very
                # first row and the pass would make no progress at all.
                if examined > 0 and (now() - started) >= budget:
                    truncated, truncation_reason, stopped_early = True, "wall_clock_budget", True
                    break
                examined += 1
                if isinstance(self.exit_strategy, WatermarkExit):
                    cursor = self.exit_strategy.advance(row)
                else:
                    cursor = self.resume_key.key_fn(row)
                last_cursor = cursor
                if process_row(row):
                    processed += 1

            if stopped_early:
                break
            if len(page) < self.page_size:
                # Exhausted: this page was the tail and every row in it was
                # examined without truncation.
                clear_cursor()
                return SweepReport(
                    examined=examined,
                    processed=processed,
                    truncated=False,
                    truncation_reason="",
                    exhausted=True,
                )
            # Full page, no truncation yet -- keep paginating within this pass.

        if last_cursor is not None:
            write_cursor(last_cursor)
        return SweepReport(
            examined=examined,
            processed=processed,
            truncated=truncated,
            truncation_reason=truncation_reason,
            exhausted=False,
        )
