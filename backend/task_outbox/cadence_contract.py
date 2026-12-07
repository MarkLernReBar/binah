"""``CadenceContractTestCase``: a subclassable assertion base for cadence adopters.

Zero-adopter platform primitive (Asana 1217090612712832, PRs 3.1-3.3), the
contract-test companion to :mod:`task_outbox.periodic_cadence` and
:mod:`task_outbox.bounded_sweep`. Provides exactly five assertion methods a
future adopter (3.4-3.6) mixes into its own test class to prove its
``PeriodicCadence``/``BoundedSweep`` wiring is correct, without hand-rolling
the bucket-stability and convergence simulations each time.

This repo's convention for pure-Python ``task_outbox`` tests (see
``tests/test_contracts.py``, ``tests/test_schedule_registry.py``) is plain
pytest, not ``unittest.TestCase``/``django.test.TestCase`` -- so this is a
plain mixin class, and its assertion methods raise via bare ``assert``
statements rather than ``self.assertEqual`` etc. Subclass it alongside a
pytest test class::

    class TestMyCadence(CadenceContractTestCase):
        def test_bucket_stability(self):
            self.assert_admits_exactly_once_per_bucket(my_cadence, at=SOME_DATETIME)

Import boundary: imports only sibling modules
(:mod:`task_outbox.periodic_cadence`, :mod:`task_outbox.bounded_sweep`) plus
``LANE_LEASE_SECONDS`` from ``task_outbox.celery`` -- nothing else from
``task_outbox``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable, Sequence

from task_outbox.bounded_sweep import (
    BoundedSweep,
    PredicateExit,
    WatermarkExit,
    derive_row_limit_from_lane,
    derive_wall_clock_budget_seconds,
)
from task_outbox.celery import LANE_LEASE_SECONDS
from task_outbox.periodic_cadence import HashPeriod, PeriodicCadence


class CadenceContractTestCase:
    """Mixin providing five cadence/sweep contract assertions. See module docstring."""

    # ------------------------------------------------------------------
    # 1. PeriodicCadence bucket-key stability / collision-freedom
    # ------------------------------------------------------------------

    def assert_admits_exactly_once_per_bucket(
        self, cadence: PeriodicCadence, *, at: datetime
    ) -> None:
        """Assert ``cadence``'s period key is stable within one bucket and
        varies across adjacent buckets.

        Established concept: within one bucket, repeated admission attempts
        collapse to one -- that is what the request-hash uniqueness
        constraint is supposed to guarantee at the ``ScheduleFamily``/
        ``TaskOutbox`` layer. Here it asserts ``PeriodicCadence``'s OWN
        bucket-key-building logic is what makes that possible: the key must
        be identical for every instant inside one bucket, and different for
        the very next one.
        """

        if not isinstance(cadence, PeriodicCadence):
            raise TypeError("assert_admits_exactly_once_per_bucket requires a PeriodicCadence")

        width = cadence.bucket_seconds
        bucket_start = _bucket_start(cadence, at)
        bucket_mid = bucket_start + timedelta(seconds=width // 2)
        bucket_end = bucket_start + timedelta(seconds=width - 1)
        next_bucket_start = bucket_start + timedelta(seconds=width)

        key_start = cadence.period_key(bucket_start)
        key_mid = cadence.period_key(bucket_mid)
        key_end = cadence.period_key(bucket_end)
        key_next = cadence.period_key(next_bucket_start)

        assert (
            key_start == key_mid
        ), f"period_key must be stable within one bucket: {key_start!r} != {key_mid!r}"
        assert (
            key_start == key_end
        ), f"period_key must be stable within one bucket: {key_start!r} != {key_end!r}"
        assert key_start != key_next, (
            "period_key must vary across adjacent buckets, but "
            f"{bucket_start!r} and {next_bucket_start!r} both hashed to {key_start!r}"
        )

    # ------------------------------------------------------------------
    # 2. Closed-population convergence
    # ------------------------------------------------------------------

    def assert_bounded_sweep_converges(
        self,
        sweep: BoundedSweep,
        *,
        population: Sequence[Any],
        key_fn: Callable[[Any], Any],
        is_done: Callable[[Any], bool] | None = None,
        mark_done: Callable[[Any], None] | None = None,
        max_passes: int = 1000,
    ) -> None:
        """Assert a bounded sweep over a FIXED population processes every row.

        Established concept: given enough passes, a bounded sweep over a
        CLOSED population eventually processes every row. Never adds
        arrivals -- see :meth:`assert_converges_under_arrivals` for the OPEN
        variant, which is a materially different test, not a superset of
        this one (and refuses to be used as a substitute for it).
        """

        rows = list(population)
        if not rows:
            raise ValueError("assert_bounded_sweep_converges requires a non-empty population")
        _require_predicate_callbacks(sweep, is_done=is_done, mark_done=mark_done)

        def _no_arrivals(pass_index: int, arrival_index: int) -> Any:
            raise AssertionError("a closed-population simulation must never request an arrival")

        processed_ids = _simulate(
            sweep,
            rows,
            passes=max_passes,
            arrival_rate=0,
            key_fn=key_fn,
            make_arrival=_no_arrivals,
            is_done=is_done,
            mark_done=mark_done,
            stop_when_all_processed=True,
        )
        missing = len(rows) - len(processed_ids)
        assert missing == 0, (
            f"bounded sweep did not converge over a closed population of {len(rows)} rows "
            f"within {max_passes} passes ({missing} row(s) never processed)"
        )

    # ------------------------------------------------------------------
    # 3. Traceability to the declared lane's lease
    # ------------------------------------------------------------------

    def assert_sweep_matches_task_lease(self, sweep: BoundedSweep) -> None:
        """Assert the sweep's derived limit/budget trace back to LANE_LEASE_SECONDS.

        Established concept: the bound a sweep enforces must be traceable to
        the declared lane's actual lease, never an independently hardcoded
        number.
        """

        assert (
            sweep.lane in LANE_LEASE_SECONDS
        ), f"{sweep.lane!r} is not a declared lane in LANE_LEASE_SECONDS"
        lease_seconds = LANE_LEASE_SECONDS[sweep.lane]

        expected_row_limit = derive_row_limit_from_lane(
            sweep.lane, assumed_max_seconds_per_row=sweep.assumed_max_seconds_per_row
        )
        assert sweep.row_limit == expected_row_limit, (
            f"sweep.row_limit ({sweep.row_limit}) does not match the value derived from "
            f"LANE_LEASE_SECONDS[{sweep.lane!r}]={lease_seconds} ({expected_row_limit})"
        )

        expected_budget = derive_wall_clock_budget_seconds(
            sweep.lane, fraction=sweep.lease_budget_fraction
        )
        assert sweep.wall_clock_budget_seconds == expected_budget, (
            f"sweep.wall_clock_budget_seconds ({sweep.wall_clock_budget_seconds}) does not "
            f"match the value derived from LANE_LEASE_SECONDS[{sweep.lane!r}]={lease_seconds} "
            f"({expected_budget})"
        )
        assert sweep.wall_clock_budget_seconds <= lease_seconds, (
            f"sweep.wall_clock_budget_seconds ({sweep.wall_clock_budget_seconds}) exceeds lane "
            f"{sweep.lane!r}'s own declared lease ({lease_seconds}s) -- it must leave headroom, "
            "not consume the whole lease"
        )

    # ------------------------------------------------------------------
    # 4. Resume key totality
    # ------------------------------------------------------------------

    def assert_resume_key_is_total(
        self,
        key_fn: Callable[[Any], Any],
        *,
        population_with_nulls: Sequence[Any],
    ) -> None:
        """Assert ``key_fn`` never evaluates to ``None`` over a population that
        includes rows with a NULL in the raw column the key coalesces.

        NEW assertion: a nullable ordering/resume key sorts unpredictably and
        cannot be seeked past a NULL boundary -- see
        ``sequences/proposal_scheduling.py``'s module docstring for the
        incident this guards against.
        """

        rows = list(population_with_nulls)
        if not rows:
            raise ValueError("assert_resume_key_is_total requires a non-empty population")
        for row in rows:
            value = key_fn(row)
            assert value is not None, f"resume key evaluated to None for row {row!r}"

    # ------------------------------------------------------------------
    # 5. Open-population convergence under sustained arrivals
    # ------------------------------------------------------------------

    def assert_converges_under_arrivals(
        self,
        sweep: BoundedSweep,
        *,
        initial_population: Sequence[Any],
        arrival_rate: int,
        passes: int,
        key_fn: Callable[[Any], Any],
        make_arrival: Callable[[int, int], Any],
        is_done: Callable[[Any], bool] | None = None,
        mark_done: Callable[[Any], None] | None = None,
    ) -> None:
        """Assert every pre-existing row is eventually processed under sustained arrivals.

        NEW assertion. Simulates an OPEN population: ``arrival_rate`` new rows
        (built by ``make_arrival(pass_index, arrival_index)``) join the
        candidate set before EACH of ``passes`` sweep passes, in addition to
        whatever is left over from prior passes. Dispatches to a
        strategy-specific simulation based on ``sweep.exit_strategy``'s
        ACTUAL declared type -- never a caller-supplied flag -- so a
        watermark-style simulation can never be run against a
        predicate-declared sweep by mistake, or vice versa.

        Requires ``arrival_rate >= 1``: a scenario with no arrivals is a
        CLOSED population dressed up as open, which is exactly what
        :meth:`assert_bounded_sweep_converges` tests -- this assertion
        refuses to degenerate into that.

        Grounded in a real historical incident (the failure CLASS this
        assertion must be able to detect, not reproduced byte for byte): an
        earlier ``approval_scheduling`` scan persisted its resume cursor for
        one truncation reason but not another, having wrongly assumed the
        other was "self-retiring". Measured in review: 60 rows created across
        30 passes, 2 arrivals/pass, at a limit of 2 -- every serviced row was
        a head arrival, and zero of 10 pre-existing tail rows were ever
        reached. Pass a ``WatermarkExit`` whose ``advance`` callback does not
        actually advance (e.g. always returns ``None``) to see this assertion
        catch the same failure class; pass a correctly advancing one to see
        it pass under identical arrival pressure.
        """

        if arrival_rate < 1:
            raise ValueError(
                "assert_converges_under_arrivals requires arrival_rate >= 1; a "
                "closed-population scenario is exactly what assert_bounded_sweep_converges "
                "tests, not this assertion"
            )
        initial_rows = list(initial_population)
        if not initial_rows:
            raise ValueError(
                "assert_converges_under_arrivals requires a non-empty initial_population"
            )
        _require_predicate_callbacks(sweep, is_done=is_done, mark_done=mark_done)

        initial_ids = {id(row) for row in initial_rows}
        rows = list(initial_rows)
        processed_ids = _simulate(
            sweep,
            rows,
            passes=passes,
            arrival_rate=arrival_rate,
            key_fn=key_fn,
            make_arrival=make_arrival,
            is_done=is_done,
            mark_done=mark_done,
        )
        missing = initial_ids - processed_ids
        assert not missing, (
            f"{len(missing)}/{len(initial_ids)} pre-existing rows were never processed within "
            f"{passes} passes under {arrival_rate}/pass arrivals -- the tail is starving (see "
            "the historical incident this assertion guards against, documented in this "
            "method's docstring)"
        )


def _require_predicate_callbacks(
    sweep: BoundedSweep,
    *,
    is_done: Callable[[Any], bool] | None,
    mark_done: Callable[[Any], None] | None,
) -> None:
    if isinstance(sweep.exit_strategy, PredicateExit) and (is_done is None or mark_done is None):
        raise TypeError(
            "a PredicateExit sweep requires both is_done and mark_done to simulate "
            "convergence -- predicate correctness comes from rows leaving the candidate set, "
            "which this simulation cannot model without them"
        )


def _bucket_start(cadence: PeriodicCadence, at: datetime) -> datetime:
    if cadence.hash_period is HashPeriod.DAY:
        return at.replace(hour=0, minute=0, second=0, microsecond=0)
    if cadence.hash_period is HashPeriod.HOUR:
        return at.replace(minute=0, second=0, microsecond=0)
    if cadence.hash_period is HashPeriod.WEEK:
        midnight = at.replace(hour=0, minute=0, second=0, microsecond=0)
        return midnight - timedelta(days=at.isoweekday() - 1)
    epoch = int(at.timestamp())
    bucket_epoch = (epoch // cadence.bucket_seconds) * cadence.bucket_seconds
    return datetime.fromtimestamp(bucket_epoch, tz=at.tzinfo)


def _simulate(
    sweep: BoundedSweep,
    rows: list[Any],
    *,
    passes: int,
    arrival_rate: int,
    key_fn: Callable[[Any], Any],
    make_arrival: Callable[[int, int], Any],
    is_done: Callable[[Any], bool] | None = None,
    mark_done: Callable[[Any], None] | None = None,
    stop_when_all_processed: bool = False,
) -> set[int]:
    """Shared in-memory simulation harness, dispatched on the declared exit strategy.

    ``fetch_page`` models exactly the distinction the two exit strategies
    document: a WATERMARK sweep's eligible set shrinks only as ``cursor``
    advances (rows are never otherwise removed -- they simply sit "behind"
    the cursor once examined); a PREDICATE sweep's eligible set additionally
    excludes anything ``is_done`` reports true for, independent of ``cursor``,
    which is a paging optimization only.
    """

    processed_ids: set[int] = set()
    box: dict[str, Any] = {"cursor": None}
    is_predicate = isinstance(sweep.exit_strategy, PredicateExit)
    if not is_predicate and not isinstance(sweep.exit_strategy, WatermarkExit):
        raise TypeError(f"unsupported exit strategy {sweep.exit_strategy!r}")

    def fetch_page(cursor: Any) -> list[Any]:
        if is_predicate:
            eligible = [
                row for row in rows if (cursor is None or key_fn(row) > cursor) and not is_done(row)
            ]
        else:
            eligible = [row for row in rows if cursor is None or key_fn(row) > cursor]
        eligible.sort(key=key_fn)
        return eligible[: sweep.page_size]

    def process_row(row: Any) -> bool:
        processed_ids.add(id(row))
        if is_predicate:
            mark_done(row)
        return True

    for pass_index in range(passes):
        for arrival_index in range(arrival_rate):
            rows.append(make_arrival(pass_index, arrival_index))
        sweep.run(
            fetch_page=fetch_page,
            read_cursor=lambda: box["cursor"],
            write_cursor=lambda value: box.__setitem__("cursor", value),
            clear_cursor=lambda: box.__setitem__("cursor", None),
            process_row=process_row,
        )
        if stop_when_all_processed and len(processed_ids) >= len(rows):
            break

    return processed_ids
