"""The deterministic arithmetic behind a nightly observation.

This is the pure core: reads in, observations out, no database and no model. It
is the part of dreaming that must be identical on every run, because its output
is a claim with a falsifier attached and a person may act on it.

The rules it encodes, and why each exists:

* **Coverage before comparison.** A week whose population is small, whose
  members were not all measured, or that came from a degraded run is a *named
  gap*, never folded into a total. A partly measured week compared with a whole
  one is how a pattern is manufactured out of an outage.
* **Baseline before a number.** Fewer than four comparable weeks can be stated
  as a direction (``direction_only`` / ``partial``), never as a percentage.
* **Majority before a claim.** A run is a pattern only when more than half its
  weeks are over the threshold.
* **Staleness and silence.** A window older than the staleness horizon is
  suppressed; tuning can mute a pair or raise its floor.
* **A falsifier on every observation**, naming the weeks that would disprove it,
  so a later run can record a false positive rather than quietly forgetting.

Adapted from the platform observation core this product's dreaming was specified
against; the constants, statuses, arithmetic fields and wording structure are
preserved, and the population's name is "people" rather than a vertical's term.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from .dreaming_config import (
    MIN_BASELINE_WEEKS,
    MIN_COVERAGE,
    MIN_POPULATION,
    STALE_AFTER_DAYS,
    TuningRule,
)

ObservationType = Literal["capacity_over_target", "cadence_over_plan"]
ObservationStatus = Literal["stated", "partial", "direction_only", "suppressed"]
OBSERVATION_TYPES: tuple[str, ...] = ("capacity_over_target", "cadence_over_plan")
_WEEK_DAYS = 7
_FORMULA = "(sum(actual) - sum(target)) / sum(target) * 100 over the run"


@dataclass(frozen=True, slots=True)
class KindWording:
    subject: str
    over_phrase: str
    action: str
    actual_label: str
    target_label: str


#: What each observation type calls the people it describes and the numbers it
#: compares. Changing a product's vocabulary means changing this table only.
KIND_WORDING: dict[str, KindWording] = {
    "capacity_over_target": KindWording(
        subject="people",
        over_phrase="over capacity",
        action="raise capacity",
        actual_label="workload",
        target_label="capacity target",
    ),
    "cadence_over_plan": KindWording(
        subject="people",
        over_phrase="over their planned cadence",
        action="raise the planned cadence",
        actual_label="sends",
        target_label="planned sends",
    ),
}


@dataclass(frozen=True, slots=True)
class Measurement:
    value: float
    unit: Literal["percent", "weeks"]


@dataclass(frozen=True, slots=True)
class Coverage:
    window_weeks: int
    visible_weeks: int
    complete: bool


@dataclass(frozen=True, slots=True)
class Arithmetic:
    window_start: date
    window_end: date
    periods_used: int
    observed_total: float
    target_total: float
    shortfall: float
    over_periods: int
    over_threshold_pct: float
    percent_raw: float | None
    percent_rounded: int | None
    input_read_ids: tuple[str, ...]
    formula: str = _FORMULA


@dataclass(frozen=True, slots=True)
class FalsePositiveRecord:
    observation_id: str
    recorded_at: datetime
    disproved_by: tuple[str, ...]
    reason: str


@dataclass(frozen=True, slots=True)
class PeriodRead:
    """One cited platform read for one comparable weekly period."""

    read_id: str
    organization_id: str
    observation_type: str
    surface: str
    population_id: str
    population_size: int
    measured_count: int
    period_start: date
    period_end: date
    actual: float
    target: float
    measured_at: datetime
    outage: bool = False

    def __post_init__(self) -> None:
        for name in ("read_id", "organization_id", "surface", "population_id"):
            if not str(getattr(self, name) or "").strip():
                raise ValueError(f"a period read needs a {name}")
        if self.observation_type not in OBSERVATION_TYPES:
            raise ValueError(f"unknown observation type {self.observation_type!r}")
        if self.population_size < 0 or self.measured_count < 0:
            raise ValueError("population counts cannot be negative")
        if self.measured_count > self.population_size:
            raise ValueError("measured_count cannot exceed population_size")
        if not isinstance(self.period_start, date) or not isinstance(self.period_end, date):
            raise ValueError("period bounds must be dates")
        if self.period_end - self.period_start != timedelta(days=_WEEK_DAYS - 1):
            raise ValueError("periods are weekly: period_end must be six days after period_start")
        for name in ("actual", "target"):
            value = float(getattr(self, name))
            if value < 0 or value != value or value in (float("inf"), float("-inf")):
                raise ValueError(f"{name} must be a finite, non-negative number")
        if not isinstance(self.measured_at, datetime) or self.measured_at.utcoffset() is None:
            raise ValueError("measured_at must be timezone-aware")


@dataclass(frozen=True, slots=True)
class ObservationTuning:
    observation_type: str
    surface: str
    muted: bool = False
    over_threshold_pct: float | None = None
    floor_pct: float | None = None

    @classmethod
    def from_rule(cls, rule: TuningRule) -> ObservationTuning:
        return cls(
            observation_type=rule.observation_type,
            surface=rule.surface,
            muted=rule.muted,
            over_threshold_pct=rule.over_threshold_pct,
            floor_pct=rule.floor_pct,
        )


@dataclass(frozen=True, slots=True)
class ObservationPolicy:
    window_weeks: int = 8
    over_threshold_pct: float = 10.0
    tuning: tuple[ObservationTuning, ...] = ()

    def __post_init__(self) -> None:
        if self.window_weeks < MIN_BASELINE_WEEKS:
            raise ValueError(f"window_weeks must be at least {MIN_BASELINE_WEEKS}")
        if self.over_threshold_pct < 0:
            raise ValueError("over_threshold_pct cannot be negative")
        pairs = [(rule.observation_type, rule.surface) for rule in self.tuning]
        if len(pairs) != len(set(pairs)):
            raise ValueError("each (observation_type, surface) pair may be tuned only once")


DEFAULT_POLICY = ObservationPolicy()


@dataclass(frozen=True, slots=True)
class Observation:
    observation_id: str
    observation_type: str
    surface: str
    organization_id: str
    population_id: str
    as_of: datetime
    status: ObservationStatus
    claim: str
    falsifier: str
    measurement: Measurement | None
    arithmetic: Arithmetic | None
    coverage: Coverage
    gaps: tuple[str, ...]
    suppression_reasons: tuple[str, ...]
    sources: tuple[PeriodRead, ...]
    false_positives: tuple[FalsePositiveRecord, ...] = ()


def compute_observations(
    reads: Sequence[PeriodRead],
    as_of: datetime,
    *,
    policy: ObservationPolicy = DEFAULT_POLICY,
) -> list[Observation]:
    """Every observation the reads support, in a stable order.

    Reads that end after ``as_of`` are not visible yet and are ignored. Two reads
    for the same week in the same group are a caller error and raise.
    """

    if as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    groups: dict[tuple[str, str, str], list[PeriodRead]] = {}
    for read in reads:
        groups.setdefault(
            (read.organization_id, read.observation_type, read.surface), []
        ).append(read)

    observations: list[Observation] = []
    for key in sorted(groups):
        group = sorted(groups[key], key=lambda read: read.period_start)
        starts = [read.period_start for read in group]
        if len(set(starts)) != len(starts):
            raise ValueError(f"duplicate read for one week in {key}")
        observation = evaluate_group(group, as_of, policy)
        if observation is not None:
            observations.append(observation)
    return observations


def evaluate_group(
    group: Sequence[PeriodRead],
    as_of: datetime,
    policy: ObservationPolicy = DEFAULT_POLICY,
) -> Observation | None:
    """One group's observation: stated, partial, direction-only, suppressed, or none."""

    visible = [read for read in group if read.period_end <= as_of.date()]
    if not visible:
        return None
    window = visible[-policy.window_weeks :]
    latest = window[-1]
    wording = KIND_WORDING.get(latest.observation_type)
    if wording is None:
        raise ValueError(f"unknown observation type {latest.observation_type!r}")
    tuning = _tuning_for(policy, latest.observation_type, latest.surface)
    threshold = (
        tuning.over_threshold_pct
        if tuning.over_threshold_pct is not None
        else policy.over_threshold_pct
    )

    if tuning.muted:
        return _suppressed(
            latest=latest,
            window=window,
            as_of=as_of,
            threshold=threshold,
            reasons=["muted by tuning for this observation type and surface"],
            visible_weeks=0,
            clean=False,
            gaps=(),
        )

    gaps = _window_gaps(window, latest.population_id, wording.subject)
    run = _trailing_run(window, latest.population_id, wording.subject)

    reasons: list[str] = []
    stale_days = (as_of.date() - latest.period_end).days
    if stale_days > STALE_AFTER_DAYS:
        reasons.append(
            f"stale: the latest week ended {latest.period_end.isoformat()}, "
            f"{stale_days} days before as_of"
        )
    for read in window:
        week = read.period_start.isoformat()
        if read.outage:
            reasons.append(f"known outage in the window: week of {week}")
        if read.population_size < MIN_POPULATION:
            reasons.append(
                f"small sample: {read.population_size} {wording.subject} in the week of {week}, "
                f"need {MIN_POPULATION}"
            )
        elif read.measured_count / read.population_size < MIN_COVERAGE:
            reasons.append(
                f"low coverage: {read.measured_count} of {read.population_size} "
                f"{wording.subject} measured in the week of {week}"
            )
    if not run:
        latest_gap = _read_gap(latest, latest.population_id, wording.subject)
        reasons.append(f"the latest week cannot be measured ({latest_gap})")
    if reasons:
        return _suppressed(
            latest=latest,
            window=window,
            as_of=as_of,
            threshold=threshold,
            reasons=reasons,
            visible_weeks=len(run),
            clean=not gaps,
            gaps=gaps,
        )

    over_count = sum(1 for read in run if _is_over(read, threshold))
    if over_count * 2 <= len(run):
        return None

    observed_total = sum(read.actual for read in run)
    target_total = sum(read.target for read in run)
    shortfall = observed_total - target_total
    clean = not gaps
    coverage = Coverage(window_weeks=len(window), visible_weeks=len(run), complete=clean)

    if clean and len(run) >= MIN_BASELINE_WEEKS:
        missing: list[str] = []
        percent_raw: float | None = None
        percent_rounded: int | None = None
        if target_total > 0:
            percent_raw = round(shortfall / target_total * 100, 6)
            percent_rounded = _round_half_up(percent_raw)
            if percent_rounded <= 0:
                missing.append(
                    f"the {len(run)}-week total is within target, so there is no shortfall to size"
                )
        else:
            missing.append(
                f"the {wording.target_label} total is zero over the window, so no percentage "
                "can be computed"
            )
        arithmetic = _arithmetic(
            run=run,
            observed_total=observed_total,
            target_total=target_total,
            shortfall=shortfall,
            over_count=over_count,
            threshold=threshold,
            percent_raw=percent_raw if not missing else None,
            percent_rounded=percent_rounded if not missing else None,
        )
        if missing:
            return _observation(
                latest=latest,
                as_of=as_of,
                threshold=threshold,
                run=run,
                coverage=coverage,
                status="direction_only",
                claim=(
                    f"Your {wording.subject} are {wording.over_phrase} most weeks. "
                    f"I cannot give a number yet: {'; '.join(missing)}."
                ),
                measurement=Measurement(value=over_count, unit="weeks"),
                arithmetic=arithmetic,
                gaps=tuple(missing),
            )
        assert percent_rounded is not None
        if tuning.floor_pct is not None and percent_rounded < tuning.floor_pct:
            return _suppressed(
                latest=latest,
                window=window,
                as_of=as_of,
                threshold=threshold,
                reasons=[f"below your floor of {tuning.floor_pct:g}%"],
                visible_weeks=len(run),
                clean=True,
                gaps=(),
            )
        return _observation(
            latest=latest,
            as_of=as_of,
            threshold=threshold,
            run=run,
            coverage=coverage,
            status="stated",
            claim=(
                f"Your {wording.subject} are {wording.over_phrase} most weeks. Over the last "
                f"{len(run)} weeks of {wording.actual_label} against {wording.target_label}, "
                f"I would {wording.action} by {percent_rounded}%."
            ),
            measurement=Measurement(value=percent_rounded, unit="percent"),
            arithmetic=arithmetic,
            gaps=(),
        )

    missing_partial = list(gaps)
    if len(run) < MIN_BASELINE_WEEKS:
        short = MIN_BASELINE_WEEKS - len(run)
        missing_partial.append(
            f"{short} more comparable {'week is' if short == 1 else 'weeks are'} needed"
        )
    return _observation(
        latest=latest,
        as_of=as_of,
        threshold=threshold,
        run=run,
        coverage=coverage,
        status="partial",
        claim=(
            f"In the {_weeks(len(run))} I can see, your {wording.subject} were "
            f"{wording.over_phrase} in {over_count} of {len(run)}. I cannot call that a "
            f"pattern yet: {'; '.join(missing_partial)}."
        ),
        measurement=Measurement(value=over_count, unit="weeks"),
        arithmetic=_arithmetic(
            run=run,
            observed_total=observed_total,
            target_total=target_total,
            shortfall=shortfall,
            over_count=over_count,
            threshold=threshold,
            percent_raw=None,
            percent_rounded=None,
        ),
        gaps=tuple(missing_partial),
    )


def check_falsifier(
    observation: Observation,
    later_reads: Sequence[PeriodRead],
    *,
    as_of: datetime,
) -> FalsePositiveRecord | None:
    """A false-positive record when the observation's falsifier has fired.

    Missing, incomplete or outage weeks mean the falsifier has not been proven,
    so no record is returned. The observation itself is never edited or removed.
    """

    if as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    if observation.status == "suppressed" or observation.arithmetic is None:
        return None
    arithmetic = observation.arithmetic
    expected = arithmetic.window_end + timedelta(days=1)
    candidates = sorted(
        (
            read
            for read in later_reads
            if read.organization_id == observation.organization_id
            and read.observation_type == observation.observation_type
            and read.surface == observation.surface
            and read.population_id == observation.population_id
            and read.period_end <= as_of.date()
        ),
        key=lambda read: read.period_start,
    )
    proof: list[PeriodRead] = []
    for read in candidates:
        if len(proof) == MIN_BASELINE_WEEKS:
            break
        if read.period_start < expected:
            continue
        if read.period_start != expected or read.outage:
            return None
        if read.measured_count != read.population_size:
            return None
        proof.append(read)
        expected = read.period_end + timedelta(days=1)
    if len(proof) < MIN_BASELINE_WEEKS:
        return None
    if any(_is_over(read, arithmetic.over_threshold_pct) for read in proof):
        return None
    return FalsePositiveRecord(
        observation_id=observation.observation_id,
        recorded_at=as_of,
        disproved_by=tuple(read.read_id for read in proof),
        reason=(
            f"the next {MIN_BASELINE_WEEKS} comparable weeks after "
            f"{arithmetic.window_end.isoformat()} were all at or under target plus "
            f"{arithmetic.over_threshold_pct:g}%"
        ),
    )


def mark_false_positive(observation: Observation, record: FalsePositiveRecord) -> Observation:
    """Append a false-positive record. The observation itself is never changed."""

    if record.observation_id != observation.observation_id:
        raise ValueError("false-positive record names a different observation")
    return replace(
        observation, false_positives=(*observation.false_positives, record)
    )


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _observation(
    *,
    latest: PeriodRead,
    as_of: datetime,
    threshold: float,
    run: Sequence[PeriodRead],
    coverage: Coverage,
    status: ObservationStatus,
    claim: str,
    measurement: Measurement | None,
    arithmetic: Arithmetic | None,
    gaps: tuple[str, ...],
) -> Observation:
    return Observation(
        observation_id=_observation_id(latest),
        observation_type=latest.observation_type,
        surface=latest.surface,
        organization_id=latest.organization_id,
        population_id=latest.population_id,
        as_of=as_of,
        status=status,
        claim=claim,
        falsifier=_falsifier_text(threshold, latest.period_end),
        measurement=measurement,
        arithmetic=arithmetic,
        coverage=coverage,
        gaps=gaps,
        suppression_reasons=(),
        sources=tuple(run),
    )


def _suppressed(
    *,
    latest: PeriodRead,
    window: Sequence[PeriodRead],
    as_of: datetime,
    threshold: float,
    reasons: Sequence[str],
    visible_weeks: int,
    clean: bool,
    gaps: Sequence[str],
) -> Observation:
    return Observation(
        observation_id=_observation_id(latest),
        observation_type=latest.observation_type,
        surface=latest.surface,
        organization_id=latest.organization_id,
        population_id=latest.population_id,
        as_of=as_of,
        status="suppressed",
        claim="",
        falsifier=_falsifier_text(threshold, latest.period_end),
        measurement=None,
        arithmetic=None,
        coverage=Coverage(
            window_weeks=len(window), visible_weeks=visible_weeks, complete=clean
        ),
        gaps=tuple(gaps),
        suppression_reasons=tuple(reasons),
        sources=tuple(window),
    )


def _arithmetic(
    *,
    run: Sequence[PeriodRead],
    observed_total: float,
    target_total: float,
    shortfall: float,
    over_count: int,
    threshold: float,
    percent_raw: float | None,
    percent_rounded: int | None,
) -> Arithmetic:
    return Arithmetic(
        window_start=run[0].period_start,
        window_end=run[-1].period_end,
        periods_used=len(run),
        observed_total=observed_total,
        target_total=target_total,
        shortfall=shortfall,
        over_periods=over_count,
        over_threshold_pct=threshold,
        percent_raw=percent_raw,
        percent_rounded=percent_rounded,
        input_read_ids=tuple(read.read_id for read in run),
    )


def _window_gaps(
    window: Sequence[PeriodRead], population_id: str, subject: str
) -> list[str]:
    """Every named gap in the window, in week order."""

    gaps: list[str] = []
    for index, read in enumerate(window):
        if index > 0:
            break_gap = _break_gap(window[index - 1], read)
            if break_gap is not None:
                gaps.append(break_gap)
        read_gap = _read_gap(read, population_id, subject)
        if read_gap is not None:
            gaps.append(read_gap)
    return gaps


def _trailing_run(
    window: Sequence[PeriodRead], population_id: str, subject: str
) -> list[PeriodRead]:
    """The latest run of comparable, back-to-back weeks ending at the latest read."""

    run: list[PeriodRead] = []
    for read in reversed(window):
        if _read_gap(read, population_id, subject) is not None:
            break
        if run and _break_gap(read, run[0]) is not None:
            break
        run.insert(0, read)
    return run


def _read_gap(read: PeriodRead, population_id: str, subject: str) -> str | None:
    week = read.period_start.isoformat()
    if read.population_id != population_id:
        return f"week of {week}: population changed to {read.population_id}"
    if read.outage:
        return f"week of {week}: platform outage"
    if read.measured_count < read.population_size:
        return (
            f"week of {week}: {read.measured_count} of {read.population_size} {subject} measured"
        )
    return None


def _break_gap(earlier: PeriodRead, later: PeriodRead) -> str | None:
    expected = earlier.period_end + timedelta(days=1)
    if later.period_start == expected:
        return None
    if later.period_start < expected:
        return f"overlapping read at the week of {later.period_start.isoformat()}"
    missing_weeks = (later.period_start - expected).days // _WEEK_DAYS
    noun = "week" if missing_weeks == 1 else "weeks"
    return f"no read for {missing_weeks} {noun} from the week of {expected.isoformat()}"


def _is_over(read: PeriodRead, threshold: float) -> bool:
    return read.actual > read.target * (1 + threshold / 100)


def _tuning_for(policy: ObservationPolicy, observation_type: str, surface: str) -> ObservationTuning:
    for rule in policy.tuning:
        if rule.observation_type == observation_type and rule.surface == surface:
            return rule
    return ObservationTuning(observation_type=observation_type, surface=surface)


def _observation_id(latest: PeriodRead) -> str:
    return ":".join(
        (
            latest.organization_id,
            latest.observation_type,
            latest.surface,
            latest.population_id,
            latest.period_end.isoformat(),
        )
    )


def _falsifier_text(threshold: float, window_end: date) -> str:
    return (
        f"Wrong if the next {MIN_BASELINE_WEEKS} comparable weeks after "
        f"{window_end.isoformat()} are all at or under target plus {threshold:g}%."
    )


def _round_half_up(value: float) -> int:
    return int(Decimal(str(value)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _weeks(count: int) -> str:
    return "1 week" if count == 1 else f"{count} weeks"


def policy_from_settings(settings: Any) -> ObservationPolicy:
    """The run's policy from :class:`~binah_providers.dreaming_config.DreamingSettings`."""

    return ObservationPolicy(
        window_weeks=int(settings.window_weeks),
        over_threshold_pct=float(settings.over_threshold_pct),
        tuning=tuple(ObservationTuning.from_rule(rule) for rule in settings.tuning),
    )


__all__ = [
    "Arithmetic",
    "Coverage",
    "DEFAULT_POLICY",
    "FalsePositiveRecord",
    "KIND_WORDING",
    "KindWording",
    "Measurement",
    "OBSERVATION_TYPES",
    "Observation",
    "ObservationPolicy",
    "ObservationStatus",
    "ObservationTuning",
    "ObservationType",
    "PeriodRead",
    "check_falsifier",
    "compute_observations",
    "evaluate_group",
    "mark_false_positive",
    "policy_from_settings",
]
