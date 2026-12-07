"""The deterministic observation arithmetic: when a pattern may be stated."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from django.test import SimpleTestCase

from binah_providers.dreaming_observation import (
    ObservationPolicy,
    ObservationTuning,
    PeriodRead,
    check_falsifier,
    compute_observations,
    mark_false_positive,
)

ORG = "11111111-1111-1111-1111-111111111111"
FIRST_MONDAY = date(2026, 9, 7)
SURFACE = "capacity"
TYPE = "capacity_over_target"


def week(
    index: int,
    *,
    actual: float = 120.0,
    target: float = 100.0,
    population: int = 5,
    measured: int = 5,
    outage: bool = False,
    population_id: str = "people-1",
    observation_type: str = TYPE,
    surface: str = SURFACE,
) -> PeriodRead:
    start = FIRST_MONDAY + timedelta(weeks=index)
    return PeriodRead(
        read_id=f"read-{index}-{observation_type}-{surface}",
        organization_id=ORG,
        observation_type=observation_type,
        surface=surface,
        population_id=population_id,
        population_size=population,
        measured_count=measured,
        period_start=start,
        period_end=start + timedelta(days=6),
        actual=actual,
        target=target,
        outage=outage,
        measured_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
    )


def after_last(index: int = 3, *, days: int = 1) -> datetime:
    end = FIRST_MONDAY + timedelta(weeks=index, days=6 + days)
    return datetime.combine(end, datetime.min.time(), tzinfo=timezone.utc)


class StatedTest(SimpleTestCase):
    def test_four_clean_weeks_over_target_state_a_percentage(self):
        reads = [week(i) for i in range(4)]
        observations = compute_observations(reads, after_last())
        self.assertEqual(len(observations), 1)
        observation = observations[0]
        self.assertEqual(observation.status, "stated")
        assert observation.measurement is not None
        self.assertEqual(observation.measurement.unit, "percent")
        self.assertEqual(observation.measurement.value, 20)
        assert observation.arithmetic is not None
        self.assertEqual(observation.arithmetic.periods_used, 4)
        self.assertEqual(observation.arithmetic.observed_total, 480)
        self.assertEqual(observation.arithmetic.target_total, 400)
        self.assertEqual(observation.arithmetic.shortfall, 80)
        self.assertEqual(
            observation.arithmetic.input_read_ids,
            tuple(f"read-{i}-{TYPE}-{SURFACE}" for i in range(4)),
        )
        self.assertEqual(len(observation.sources), 4)
        self.assertTrue(observation.coverage.complete)
        self.assertIn("raise capacity by 20%", observation.claim)
        self.assertIn("Wrong if the next 4 comparable weeks", observation.falsifier)

    def test_a_minority_of_over_weeks_is_not_a_pattern(self):
        reads = [week(0), week(1, actual=90), week(2, actual=90), week(3, actual=90)]
        self.assertEqual(compute_observations(reads, after_last()), [])

    def test_the_window_policy_bounds_how_many_weeks_are_used(self):
        reads = [week(i) for i in range(8)]
        policy = ObservationPolicy(window_weeks=4, over_threshold_pct=10)
        observation = compute_observations(reads, after_last(7), policy=policy)[0]
        assert observation.arithmetic is not None
        self.assertEqual(observation.arithmetic.periods_used, 4)
        self.assertEqual(observation.arithmetic.window_start, FIRST_MONDAY + timedelta(weeks=4))

    def test_a_tuned_threshold_changes_what_counts_as_over(self):
        reads = [week(i, actual=112) for i in range(4)]
        default = compute_observations(reads, after_last())
        self.assertEqual(default[0].status, "stated")
        tuned = compute_observations(
            reads,
            after_last(),
            policy=ObservationPolicy(
                over_threshold_pct=10,
                tuning=(ObservationTuning(TYPE, SURFACE, over_threshold_pct=20),),
            ),
        )
        self.assertEqual(tuned, [])


class PartialAndDirectionTest(SimpleTestCase):
    def test_three_weeks_are_a_direction_not_a_percentage(self):
        reads = [week(i) for i in range(3)]
        observation = compute_observations(reads, after_last(2))[0]
        self.assertEqual(observation.status, "partial")
        self.assertIsNotNone(observation.measurement)
        assert observation.measurement is not None
        self.assertEqual(observation.measurement.unit, "weeks")
        self.assertIn("1 more comparable week", observation.claim)
        assert observation.arithmetic is not None
        self.assertIsNone(observation.arithmetic.percent_rounded)

    def test_a_zero_target_gives_a_direction_only_claim(self):
        reads = [week(i, target=0.0, actual=10.0) for i in range(5)]
        observation = compute_observations(reads, after_last(4))[0]
        self.assertEqual(observation.status, "direction_only")
        self.assertIn("total is zero", observation.claim)
        assert observation.arithmetic is not None
        self.assertIsNone(observation.arithmetic.percent_rounded)

    def test_within_target_totals_give_no_percentage(self):
        # A majority of weeks are individually over, yet the window's totals net
        # out: there is a direction but no shortfall to size.
        reads = [
            week(0, actual=150, target=100),
            week(1, actual=150, target=100),
            week(2, actual=150, target=100),
            week(3, actual=30, target=200),
        ]
        observation = compute_observations(reads, after_last())[0]
        self.assertEqual(observation.status, "direction_only")
        self.assertIn("within target", observation.claim)


class SuppressionTest(SimpleTestCase):
    def test_a_small_population_is_a_named_sample_problem(self):
        reads = [week(i, population=2, measured=2) for i in range(4)]
        observation = compute_observations(reads, after_last())[0]
        self.assertEqual(observation.status, "suppressed")
        self.assertTrue(any("small sample" in reason for reason in observation.suppression_reasons))

    def test_low_coverage_is_a_named_coverage_problem(self):
        reads = [week(i, population=5, measured=2) for i in range(4)]
        observation = compute_observations(reads, after_last())[0]
        self.assertEqual(observation.status, "suppressed")
        self.assertTrue(any("low coverage" in reason for reason in observation.suppression_reasons))

    def test_an_outage_week_is_named_and_breaks_the_run(self):
        reads = [week(0), week(1, outage=True), week(2), week(3)]
        observation = compute_observations(reads, after_last())[0]
        self.assertEqual(observation.status, "suppressed")
        reasons = " ".join(observation.suppression_reasons)
        self.assertIn("outage", reasons)

    def test_a_stale_window_is_suppressed(self):
        reads = [week(i) for i in range(4)]
        observation = compute_observations(reads, after_last(days=30))[0]
        self.assertEqual(observation.status, "suppressed")
        self.assertTrue(any("stale" in reason for reason in observation.suppression_reasons))

    def test_a_missing_week_is_named_in_the_gaps(self):
        reads = [week(0), week(1), week(3), week(4)]
        observation = compute_observations(reads, after_last(4))[0]
        self.assertEqual(observation.status, "partial")
        gaps = " ".join(observation.gaps)
        self.assertIn("no read for 1 week", gaps)

    def test_a_changed_population_is_named_as_a_gap_not_compared(self):
        reads = [week(0), week(1), week(2), week(3, population_id="people-2")]
        observation = compute_observations(reads, after_last())[0]
        self.assertEqual(observation.status, "partial")
        self.assertIn("population changed", " ".join(observation.gaps))
        assert observation.arithmetic is not None
        self.assertEqual(observation.arithmetic.periods_used, 1)

    def test_muting_a_pair_suppresses_it(self):
        reads = [week(i) for i in range(4)]
        observation = compute_observations(
            reads,
            after_last(),
            policy=ObservationPolicy(
                over_threshold_pct=10, tuning=(ObservationTuning(TYPE, SURFACE, muted=True),)
            ),
        )[0]
        self.assertEqual(observation.status, "suppressed")
        self.assertIn("muted", observation.suppression_reasons[0])

    def test_a_floor_suppresses_a_small_shortfall(self):
        reads = [week(i, actual=105, target=100) for i in range(4)]
        observation = compute_observations(
            reads,
            after_last(),
            policy=ObservationPolicy(
                over_threshold_pct=1, tuning=(ObservationTuning(TYPE, SURFACE, floor_pct=20),)
            ),
        )[0]
        self.assertEqual(observation.status, "suppressed")
        self.assertIn("below your floor", observation.suppression_reasons[0])


class ReadValidationTest(SimpleTestCase):
    def test_a_monthly_period_is_refused(self):
        start = FIRST_MONDAY
        with self.assertRaises(ValueError):
            PeriodRead(
                read_id="r",
                organization_id=ORG,
                observation_type=TYPE,
                surface=SURFACE,
                population_id="p",
                population_size=5,
                measured_count=5,
                period_start=start,
                period_end=start + timedelta(days=27),
                actual=1.0,
                target=1.0,
                measured_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
            )

    def test_measured_more_than_population_is_refused(self):
        with self.assertRaises(ValueError):
            week(0, population=3, measured=4)

    def test_negative_and_non_finite_values_are_refused(self):
        with self.assertRaises(ValueError):
            week(0, actual=-1)
        with self.assertRaises(ValueError):
            week(0, target=float("inf"))

    def test_a_naive_measurement_instant_is_refused(self):
        with self.assertRaises(ValueError):
            PeriodRead(
                read_id="r",
                organization_id=ORG,
                observation_type=TYPE,
                surface=SURFACE,
                population_id="p",
                population_size=5,
                measured_count=5,
                period_start=FIRST_MONDAY,
                period_end=FIRST_MONDAY + timedelta(days=6),
                actual=1.0,
                target=1.0,
                measured_at=datetime(2026, 11, 1),
            )

    def test_duplicate_weeks_are_a_caller_error(self):
        reads = [week(0), week(0)]
        with self.assertRaises(ValueError):
            compute_observations(reads, after_last())

    def test_a_naive_as_of_is_refused(self):
        with self.assertRaises(ValueError):
            compute_observations([week(0)], datetime(2026, 11, 1))

    def test_reads_that_end_after_the_instant_are_not_visible(self):
        reads = [week(i) for i in range(4)]
        before_any_week_ended = datetime(2026, 9, 1, tzinfo=timezone.utc)
        self.assertEqual(compute_observations(reads, before_any_week_ended), [])


class FalsifierTest(SimpleTestCase):
    def _stated(self):
        reads = [week(i) for i in range(4)]
        return compute_observations(reads, after_last())[0]

    def test_the_next_four_comparable_weeks_disprove_the_observation(self):
        observation = self._stated()
        later = [week(4 + i, actual=95, target=100) for i in range(4)]
        record = check_falsifier(observation, later, as_of=after_last(7))
        assert record is not None
        self.assertEqual(len(record.disproved_by), 4)
        self.assertIn("were all at or under target", record.reason)

    def test_one_week_still_over_target_does_not_disprove_it(self):
        observation = self._stated()
        later = [week(4 + i, actual=95, target=100) for i in range(3)] + [
            week(7, actual=150, target=100)
        ]
        self.assertIsNone(check_falsifier(observation, later, as_of=after_last(7)))

    def test_a_missing_week_means_the_falsifier_has_not_fired(self):
        observation = self._stated()
        later = [week(4, actual=95, target=100), week(6, actual=95, target=100)]
        self.assertIsNone(check_falsifier(observation, later, as_of=after_last(7)))

    def test_an_incomplete_week_means_the_falsifier_has_not_fired(self):
        observation = self._stated()
        later = [week(4 + i, actual=95, target=100, population=5, measured=4) for i in range(4)]
        self.assertIsNone(check_falsifier(observation, later, as_of=after_last(7)))

    def test_a_suppressed_observation_has_no_falsifier_to_fire(self):
        observation = compute_observations(
            [week(i, population=2, measured=2) for i in range(4)], after_last()
        )[0]
        self.assertIsNone(check_falsifier(observation, [week(4)], as_of=after_last(4)))

    def test_marking_a_false_positive_keeps_the_observation(self):
        observation = self._stated()
        record = check_falsifier(
            observation, [week(4 + i, actual=95, target=100) for i in range(4)], as_of=after_last(7)
        )
        assert record is not None
        marked = mark_false_positive(observation, record)
        self.assertEqual(marked.observation_id, observation.observation_id)
        self.assertEqual(len(marked.false_positives), 1)
        self.assertEqual(observation.false_positives, ())
