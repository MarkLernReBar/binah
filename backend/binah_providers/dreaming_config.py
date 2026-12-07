"""Nightly dreaming's configuration, in one place, validated before a night starts.

The observation core's policy constants live here because they are *policy*, not
implementation: the minimum baseline, the minimum population, the minimum
coverage and the staleness horizon are what make a pattern defensible. A night
whose settings cannot be honoured is refused with :class:`DreamingConfigError`;
it never runs with a silently different window or threshold.

Settings are read from Django settings under ``BINAH_PROVIDERS['dreaming']`` and
can be overridden per deployment by ``BINAH_DREAMING_*`` environment variables,
which is how a container is configured without a code change.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config_values import (
    parse_bool_value,
    parse_float_value,
    parse_int_value,
)
from .contracts import DreamingConfigError

#: A pattern needs this many comparable weeks before it can be stated as a number.
MIN_BASELINE_WEEKS = 4
#: A week with fewer people than this is a small sample and cannot support a pattern.
MIN_POPULATION = 3
#: A week where fewer than this share of the population was measured is incomplete.
MIN_COVERAGE = 0.5
#: A window whose latest week ended longer ago than this is stale.
STALE_AFTER_DAYS = 14
#: Weeks read per night. Must be at least ``MIN_BASELINE_WEEKS``.
DEFAULT_WINDOW_WEEKS = 8
#: A week is "over" when it exceeds target by more than this percentage.
DEFAULT_OVER_THRESHOLD_PCT = 10.0
DEFAULT_TIMEZONE = "UTC"
DEFAULT_PHRASER_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class TuningRule:
    """Mute, threshold or floor for one ``(observation_type, surface)`` pair."""

    observation_type: str
    surface: str
    muted: bool = False
    over_threshold_pct: float | None = None
    floor_pct: float | None = None

    def __post_init__(self) -> None:
        if not str(self.observation_type or "").strip():
            raise DreamingConfigError("a tuning rule needs an observation type")
        if not str(self.surface or "").strip():
            raise DreamingConfigError("a tuning rule needs a surface")
        for name in ("over_threshold_pct", "floor_pct"):
            value = getattr(self, name)
            if value is not None and value < 0:
                raise DreamingConfigError(f"{name} cannot be negative")


@dataclass(frozen=True, slots=True)
class DreamingSettings:
    """Everything one night's behaviour depends on, and nothing else."""

    enabled: bool = True
    window_weeks: int = DEFAULT_WINDOW_WEEKS
    over_threshold_pct: float = DEFAULT_OVER_THRESHOLD_PCT
    tuning: tuple[TuningRule, ...] = field(default_factory=tuple)
    timezone_name: str = DEFAULT_TIMEZONE
    phraser_enabled: bool = True
    phraser_timeout_seconds: float = DEFAULT_PHRASER_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        if self.window_weeks < MIN_BASELINE_WEEKS:
            raise DreamingConfigError(
                f"window_weeks must be at least {MIN_BASELINE_WEEKS}; "
                f"a shorter window cannot carry a baseline"
            )
        if self.over_threshold_pct < 0:
            raise DreamingConfigError("over_threshold_pct cannot be negative")
        if self.phraser_timeout_seconds <= 0:
            raise DreamingConfigError("phraser_timeout_seconds must be positive")
        pairs = [(rule.observation_type, rule.surface) for rule in self.tuning]
        if len(pairs) != len(set(pairs)):
            raise DreamingConfigError(
                "each (observation_type, surface) pair may be tuned only once"
            )
        try:
            ZoneInfo(self.timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise DreamingConfigError(
                f"unknown dreaming timezone {self.timezone_name!r}"
            ) from exc

    @property
    def timezone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)

    def local_night(self, now: datetime | None = None) -> date:
        """The calendar night in the configured timezone."""

        moment = now or datetime.now(tz=timezone.utc)
        if moment.tzinfo is None:
            raise DreamingConfigError("the clock value must be timezone-aware")
        return moment.astimezone(self.timezone).date()


def parse_bool(value: object, *, name: str) -> bool:
    return parse_bool_value(value, name=name, error=DreamingConfigError)


def _parse_int(value: object, *, name: str) -> int:
    return parse_int_value(value, name=name, error=DreamingConfigError)


def _parse_float(value: object, *, name: str) -> float:
    return parse_float_value(value, name=name, error=DreamingConfigError)


def _tuning_from(value: object) -> tuple[TuningRule, ...]:
    if value in (None, ""):
        return ()
    if isinstance(value, (Mapping, str, bytes)):
        raise DreamingConfigError("dreaming tuning must be a list of rule mappings")
    if not isinstance(value, Sequence):
        raise DreamingConfigError("dreaming tuning must be a list of rule mappings")
    rules: list[TuningRule] = []
    for raw in value:
        if not isinstance(raw, Mapping):
            raise DreamingConfigError("each tuning rule must be a mapping")
        threshold = raw.get("over_threshold_pct")
        floor = raw.get("floor_pct")
        rules.append(
            TuningRule(
                observation_type=str(raw.get("observation_type", "")),
                surface=str(raw.get("surface", "")),
                muted=parse_bool(raw.get("muted", False), name="tuning.muted"),
                over_threshold_pct=(
                    None if threshold in (None, "") else _parse_float(threshold, name="over_threshold_pct")
                ),
                floor_pct=None if floor in (None, "") else _parse_float(floor, name="floor_pct"),
            )
        )
    return tuple(rules)


def settings_from_mapping(
    mapping: Mapping[str, object] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> DreamingSettings:
    """Build settings from a mapping, then apply environment overrides.

    Every value is validated by the dataclass, so a bad setting raises here and
    not four hundred lines into a night.
    """

    values: dict[str, object] = dict(mapping or {})
    env = environ if environ is not None else os.environ
    if "enabled" in values:
        values["enabled"] = parse_bool(values["enabled"], name="dreaming.enabled")
    if "phraser_enabled" in values:
        values["phraser_enabled"] = parse_bool(
            values["phraser_enabled"], name="dreaming.phraser_enabled"
        )
    tuning = _tuning_from(values.get("tuning"))
    values["tuning"] = tuning

    if env.get("BINAH_DREAMING_ENABLED", "") != "":
        values["enabled"] = parse_bool(env["BINAH_DREAMING_ENABLED"], name="BINAH_DREAMING_ENABLED")
    if env.get("BINAH_DREAMING_PHRASER_ENABLED", "") != "":
        values["phraser_enabled"] = parse_bool(
            env["BINAH_DREAMING_PHRASER_ENABLED"], name="BINAH_DREAMING_PHRASER_ENABLED"
        )
    if env.get("BINAH_DREAMING_WINDOW_WEEKS", "").strip():
        values["window_weeks"] = _parse_int(
            env["BINAH_DREAMING_WINDOW_WEEKS"], name="BINAH_DREAMING_WINDOW_WEEKS"
        )
    if env.get("BINAH_DREAMING_OVER_THRESHOLD_PCT", "").strip():
        values["over_threshold_pct"] = _parse_float(
            env["BINAH_DREAMING_OVER_THRESHOLD_PCT"], name="BINAH_DREAMING_OVER_THRESHOLD_PCT"
        )
    if env.get("BINAH_DREAMING_PHRASER_TIMEOUT_SECONDS", "").strip():
        values["phraser_timeout_seconds"] = _parse_float(
            env["BINAH_DREAMING_PHRASER_TIMEOUT_SECONDS"],
            name="BINAH_DREAMING_PHRASER_TIMEOUT_SECONDS",
        )
    if env.get("BINAH_DREAMING_TIMEZONE", "").strip():
        values["timezone_name"] = env["BINAH_DREAMING_TIMEZONE"].strip()

    known = {
        "enabled",
        "window_weeks",
        "over_threshold_pct",
        "tuning",
        "timezone_name",
        "phraser_enabled",
        "phraser_timeout_seconds",
    }
    unknown = sorted(set(values) - known)
    if unknown:
        raise DreamingConfigError(f"unknown dreaming setting(s): {', '.join(unknown)}")

    return DreamingSettings(
        enabled=bool(values.get("enabled", True)),
        window_weeks=_parse_int(values.get("window_weeks", DEFAULT_WINDOW_WEEKS), name="window_weeks"),
        over_threshold_pct=_parse_float(
            values.get("over_threshold_pct", DEFAULT_OVER_THRESHOLD_PCT),
            name="over_threshold_pct",
        ),
        tuning=cast(tuple[TuningRule, ...], values.get("tuning") or ()),
        timezone_name=str(values.get("timezone_name", DEFAULT_TIMEZONE) or DEFAULT_TIMEZONE),
        phraser_enabled=bool(values.get("phraser_enabled", True)),
        phraser_timeout_seconds=_parse_float(
            values.get("phraser_timeout_seconds", DEFAULT_PHRASER_TIMEOUT_SECONDS),
            name="phraser_timeout_seconds",
        ),
    )


def read_dreaming_settings() -> DreamingSettings:
    """The deployment's dreaming settings. Safe to call per night, not cached."""

    from .config import providers_setting

    return settings_from_mapping(providers_setting("dreaming", {}) or {})


__all__ = [
    "DEFAULT_OVER_THRESHOLD_PCT",
    "DEFAULT_PHRASER_TIMEOUT_SECONDS",
    "DEFAULT_TIMEZONE",
    "DEFAULT_WINDOW_WEEKS",
    "DreamingSettings",
    "MIN_BASELINE_WEEKS",
    "MIN_COVERAGE",
    "MIN_POPULATION",
    "STALE_AFTER_DAYS",
    "TuningRule",
    "parse_bool",
    "read_dreaming_settings",
    "settings_from_mapping",
]
