"""Stored weekly reads: the window, the organization boundary, and bad rows."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

from django.test import TestCase

from binah_providers.dreaming_reads import (
    forget_period_reads,
    load_period_reads,
    population_id_for,
    record_period_read,
    week_window,
)
from binah_providers.models import ObservationPeriodRead

ORG = uuid.UUID("11111111-1111-1111-1111-111111111111")
OTHER = uuid.UUID("22222222-2222-2222-2222-222222222222")
FIRST_MONDAY = date(2026, 9, 7)
MEASURED_AT = datetime(2026, 11, 1, 6, 0, tzinfo=timezone.utc)


def record(index: int, *, organization_id: uuid.UUID = ORG, **overrides):
    start = FIRST_MONDAY + timedelta(weeks=index)
    options = {
        "organization_id": organization_id,
        "observation_type": "capacity_over_target",
        "surface": "capacity",
        "population_id": "people-1",
        "population_size": 5,
        "measured_count": 5,
        "period_start": start,
        "period_end": start + timedelta(days=6),
        "actual": 120.0,
        "target": 100.0,
        "measured_at": MEASURED_AT,
    }
    options.update(overrides)
    return record_period_read(**options)


class WindowTest(TestCase):
    def test_the_window_ends_on_the_sunday_before_as_of(self):
        # Monday 2026-10-05: the last complete week is 21-27 September... no:
        # the Sunday before Monday is 4 October, whose week began 28 September.
        windows = week_window(date(2026, 10, 5), weeks=2)
        self.assertEqual(
            windows,
            ((date(2026, 9, 21), date(2026, 9, 27)), (date(2026, 9, 28), date(2026, 10, 4))),
        )

    def test_a_sunday_as_of_still_excludes_the_running_week(self):
        windows = week_window(date(2026, 10, 4), weeks=1)
        self.assertEqual(windows[0][1], date(2026, 9, 27))

    def test_a_week_count_below_one_is_refused(self):
        with self.assertRaises(ValueError):
            week_window(date(2026, 10, 5), weeks=0)


class LoadTest(TestCase):
    def test_the_loader_returns_complete_weeks_in_order(self):
        for index in range(5):
            record(index, actual=100.0 + index)
        reads = load_period_reads(ORG, date(2026, 10, 12), weeks=8)
        self.assertEqual(len(reads), 5)
        self.assertEqual([read.period_start for read in reads], [FIRST_MONDAY + timedelta(weeks=i) for i in range(5)])
        self.assertEqual(reads[-1].actual, 104.0)
        self.assertEqual(reads[0].read_id, "capacity_over_target:capacity:people-1:2026-09-07")

    def test_another_organizations_reads_are_never_returned(self):
        record(0)
        record(1, organization_id=OTHER)
        reads = load_period_reads(ORG, date(2026, 10, 12))
        self.assertEqual(len(reads), 1)
        self.assertTrue(all(read.organization_id == str(ORG) for read in reads))

    def test_rows_outside_the_window_are_not_read(self):
        record(0)
        record(8)
        reads = load_period_reads(ORG, date(2026, 10, 12), weeks=5)
        self.assertEqual([read.period_start for read in reads], [FIRST_MONDAY])
        self.assertEqual(load_period_reads(ORG, date(2026, 10, 12), weeks=4), [])

    def test_a_week_needs_all_seven_days_to_be_stored(self):
        with self.assertRaises(ValueError):
            record(0, period_end=FIRST_MONDAY + timedelta(days=3))

    def test_storing_the_same_week_updates_the_same_cited_read(self):
        record(0, actual=100.0)
        record(0, actual=130.0)
        self.assertEqual(ObservationPeriodRead.objects.count(), 1)
        reads = load_period_reads(ORG, date(2026, 10, 12))
        self.assertEqual(reads[0].actual, 130.0)

    def test_a_stored_row_that_cannot_be_read_raises_naming_the_read(self):
        row = record(0)
        ObservationPeriodRead.objects.filter(pk=row.pk).update(
            period_end=FIRST_MONDAY + timedelta(days=30)
        )
        with self.assertRaises(ValueError) as caught:
            load_period_reads(ORG, date(2026, 10, 12))
        self.assertIn(row.read_id, str(caught.exception))

    def test_an_unparseable_organization_id_is_refused(self):
        with self.assertRaises(ValueError):
            load_period_reads("org-1", date(2026, 10, 12))

    def test_forgetting_old_reads_is_bounded_by_organization_and_date(self):
        record(0)
        record(1)
        record(2, organization_id=OTHER)
        deleted = forget_period_reads(ORG, before=FIRST_MONDAY + timedelta(weeks=1))
        self.assertEqual(deleted, 1)
        self.assertEqual(ObservationPeriodRead.objects.count(), 2)

    def test_population_identity_changes_when_the_roster_changes(self):
        first = population_id_for(["a@example.com", "b@example.com"])
        self.assertEqual(first, population_id_for(["b@example.com", "a@example.com"]))
        self.assertNotEqual(first, population_id_for(["a@example.com"]))
        self.assertTrue(first.startswith("people-"))
