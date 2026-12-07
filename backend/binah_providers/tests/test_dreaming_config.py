"""Nightly dreaming's settings: defaults, overrides, and refusals."""

from __future__ import annotations

from datetime import date, datetime, timezone

from django.test import SimpleTestCase, override_settings

from binah_providers.contracts import DreamingConfigError
from binah_providers.dreaming_config import (
    DEFAULT_WINDOW_WEEKS,
    MIN_BASELINE_WEEKS,
    DreamingSettings,
    read_dreaming_settings,
    settings_from_mapping,
)


class SettingsTest(SimpleTestCase):
    def test_defaults_are_the_published_policy(self):
        settings = settings_from_mapping({}, environ={})
        self.assertTrue(settings.enabled)
        self.assertEqual(settings.window_weeks, DEFAULT_WINDOW_WEEKS)
        self.assertGreaterEqual(settings.window_weeks, MIN_BASELINE_WEEKS)
        self.assertEqual(settings.over_threshold_pct, 10.0)
        self.assertEqual(settings.timezone_name, "UTC")
        self.assertEqual(settings.tuning, ())

    def test_environment_overrides_settings(self):
        settings = settings_from_mapping(
            {"dreaming": None} if False else {"window_weeks": 8},
            environ={
                "BINAH_DREAMING_WINDOW_WEEKS": "12",
                "BINAH_DREAMING_OVER_THRESHOLD_PCT": "5.5",
                "BINAH_DREAMING_ENABLED": "false",
                "BINAH_DREAMING_TIMEZONE": "America/Chicago",
            },
        )
        self.assertEqual(settings.window_weeks, 12)
        self.assertEqual(settings.over_threshold_pct, 5.5)
        self.assertFalse(settings.enabled)
        self.assertEqual(settings.timezone_name, "America/Chicago")

    def test_a_window_shorter_than_the_baseline_is_refused(self):
        with self.assertRaises(DreamingConfigError):
            settings_from_mapping({"window_weeks": 2}, environ={})

    def test_a_negative_threshold_is_refused(self):
        with self.assertRaises(DreamingConfigError):
            settings_from_mapping({"over_threshold_pct": -1}, environ={})

    def test_an_unknown_timezone_is_refused(self):
        with self.assertRaises(DreamingConfigError):
            settings_from_mapping({"timezone_name": "Mars/Olympus"}, environ={})

    def test_duplicate_tuning_pairs_are_refused(self):
        with self.assertRaises(DreamingConfigError):
            settings_from_mapping(
                {
                    "tuning": [
                        {"observation_type": "capacity_over_target", "surface": "capacity"},
                        {"observation_type": "capacity_over_target", "surface": "capacity"},
                    ]
                },
                environ={},
            )

    def test_an_unknown_setting_is_refused_rather_than_ignored(self):
        with self.assertRaises(DreamingConfigError):
            settings_from_mapping({"window_week": 8}, environ={})

    def test_a_non_boolean_switch_is_refused(self):
        with self.assertRaises(DreamingConfigError):
            settings_from_mapping({}, environ={"BINAH_DREAMING_ENABLED": "maybe"})

    def test_tuning_parses_threshold_floor_and_mute(self):
        settings = settings_from_mapping(
            {
                "tuning": [
                    {
                        "observation_type": "cadence_over_plan",
                        "surface": "sequences",
                        "muted": True,
                        "over_threshold_pct": 15,
                        "floor_pct": 25,
                    }
                ]
            },
            environ={},
        )
        rule = settings.tuning[0]
        self.assertTrue(rule.muted)
        self.assertEqual(rule.over_threshold_pct, 15)
        self.assertEqual(rule.floor_pct, 25)


class NightTest(SimpleTestCase):
    def test_the_night_is_the_local_calendar_date(self):
        settings = DreamingSettings(timezone_name="America/Chicago")
        # 02:00 UTC on 3 December is still 2 December in Chicago.
        self.assertEqual(
            settings.local_night(datetime(2026, 12, 3, 2, 0, tzinfo=timezone.utc)),
            date(2026, 12, 2),
        )

    def test_a_naive_clock_value_is_refused(self):
        with self.assertRaises(DreamingConfigError):
            DreamingSettings().local_night(datetime(2026, 12, 3, 2, 0))


class ReadSettingsTest(SimpleTestCase):
    @override_settings(
        BINAH_PROVIDERS={
            "secret_key": "",
            "autoregister": False,
            "dreaming": {"window_weeks": 10, "over_threshold_pct": 12},
        }
    )
    def test_settings_come_from_django_settings(self):
        self.assertEqual(read_dreaming_settings().window_weeks, 10)
        self.assertEqual(read_dreaming_settings().over_threshold_pct, 12)

    @override_settings(BINAH_PROVIDERS={})
    def test_an_empty_namespace_uses_defaults(self):
        self.assertEqual(read_dreaming_settings().window_weeks, DEFAULT_WINDOW_WEEKS)
