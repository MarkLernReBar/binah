"""Derive a segmented task's outbox lease from its time limits and the sweep.

THE DEFECT (FAULT-1 row A10). The research stage lease was 900 s and the
Celery hard time limit was also 900 s. Two literals that happen to be equal
race: the lease can expire, the sweep can return the row to pending, and a
second worker can start the same stage while the first one is still inside its
hard limit. Both then call paid providers.

THE RULE. A lease must outlive the longest a worker may hold the stage (the
hard time limit) plus one full sweep interval (the most the sweep can lag) plus
a margin for clock skew and the claim round trip. The lease is therefore
DERIVED from those settings, never written down as a second number that can
drift, and ``derive_lease_seconds`` refuses any configuration that breaks the
rule. Every value is a setting (environment, through ``task_outbox.env_config``), so an
operator who raises the hard limit raises the lease with it.
"""

from __future__ import annotations

from dataclasses import dataclass

from task_outbox.env_config import env as config

#: Seconds between expired-lease sweeps. One value for the deployed Celery beat
#: entry and the local dispatcher loop, so the lease derivation reads the same
#: cadence the sweeper really runs at.
TASK_OUTBOX_SWEEP_INTERVAL_SECONDS: float = config(
    "TASK_OUTBOX_SWEEP_INTERVAL_SECONDS", default=30.0, cast=float
)

#: Extra seconds on top of hard limit + sweep interval: clock skew between the
#: app and the database (``OUTBOX_CLOCK_SKEW_ALLOWANCE_SECONDS``) plus the claim
#: and settlement round trips.
TASK_OUTBOX_LEASE_MARGIN_SECONDS: float = config(
    "TASK_OUTBOX_LEASE_MARGIN_SECONDS", default=30.0, cast=float
)


class LeaseConfigurationError(ValueError):
    """The time limits and the lease cannot keep one delivery per stage."""


@dataclass(frozen=True)
class SegmentedTaskLimits:
    soft_time_limit_seconds: int
    hard_time_limit_seconds: int
    lease_seconds: int


def derive_lease_seconds(
    *,
    hard_time_limit_seconds: float,
    sweep_interval_seconds: float = TASK_OUTBOX_SWEEP_INTERVAL_SECONDS,
    margin_seconds: float = TASK_OUTBOX_LEASE_MARGIN_SECONDS,
) -> int:
    """The smallest whole-second lease that outlives the hard limit and one sweep."""

    hard = float(hard_time_limit_seconds)
    sweep = float(sweep_interval_seconds)
    margin = float(margin_seconds)
    if hard <= 0:
        raise LeaseConfigurationError("hard time limit must be positive")
    if sweep <= 0:
        raise LeaseConfigurationError("sweep interval must be positive")
    if margin < 0:
        raise LeaseConfigurationError("lease margin must not be negative")
    lease = int(-(-(hard + sweep + margin) // 1))  # ceil without math import
    assert_lease_outlives_hard_limit(
        lease_seconds=lease,
        hard_time_limit_seconds=hard,
        sweep_interval_seconds=sweep,
    )
    return lease


def assert_lease_outlives_hard_limit(
    *,
    lease_seconds: float,
    hard_time_limit_seconds: float,
    sweep_interval_seconds: float = TASK_OUTBOX_SWEEP_INTERVAL_SECONDS,
    soft_time_limit_seconds: float | None = None,
) -> None:
    """Refuse a lease that a hard-killed or slow stage could outlast."""

    if float(lease_seconds) <= float(hard_time_limit_seconds) + float(
        sweep_interval_seconds
    ):
        raise LeaseConfigurationError(
            f"lease {lease_seconds}s must exceed hard time limit "
            f"{hard_time_limit_seconds}s + sweep interval {sweep_interval_seconds}s; "
            "otherwise a second delivery can start while the first still runs"
        )
    if soft_time_limit_seconds is not None and not (
        0 < float(soft_time_limit_seconds) < float(hard_time_limit_seconds)
    ):
        raise LeaseConfigurationError(
            f"soft time limit {soft_time_limit_seconds}s must be positive and below "
            f"the hard time limit {hard_time_limit_seconds}s"
        )


def segmented_task_limits(
    *, soft_setting: str, hard_setting: str, soft_default: int, hard_default: int
) -> SegmentedTaskLimits:
    """Read one task family's limits from settings and derive its lease."""

    soft = config(soft_setting, default=soft_default, cast=int)
    hard = config(hard_setting, default=hard_default, cast=int)
    lease = derive_lease_seconds(hard_time_limit_seconds=hard)
    assert_lease_outlives_hard_limit(
        lease_seconds=lease,
        hard_time_limit_seconds=hard,
        soft_time_limit_seconds=soft,
    )
    return SegmentedTaskLimits(
        soft_time_limit_seconds=soft,
        hard_time_limit_seconds=hard,
        lease_seconds=lease,
    )
