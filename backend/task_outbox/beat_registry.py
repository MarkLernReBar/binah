"""The one declaration of this product's recurring celery beat entries.

WHY A DECLARATION AND NOT A SCHEDULER TABLE
-------------------------------------------

The source tree kept its schedule in ``django_celery_beat`` rows and guarded
those rows against undeclared content, because a database-backed schedule is an
operator-editable, free-text surface that also happens to sit in the tenant
database. Binah has no database scheduler: ``binah/celery.py`` runs
``app.autodiscover_tasks()`` and ``celery -A binah.celery beat`` reads
``app.conf.beat_schedule``, so the entries ARE code.

That changes what can go wrong rather than removing the need for a declaration.
A beat entry is still: a task name that must be registered, an argument shape
that must match the task's signature, and a cadence -- and a typo in any of the
three fails at RUN time, in a process whose only symptom is a schedule that
never fires. So the entries are declared here, once, with their argument shape,
and :func:`install_beat_schedule` refuses a conflicting key instead of letting
one import silently replace another's entry.

WHAT IS DECLARED, AND WHY EACH ONE EXISTS
-----------------------------------------

``task_outbox`` owns five recurring jobs and adds one per shard:

* ``drain_registered_work`` (5 s) releases and publishes due outbox rows;
* ``sweep_expired_work`` (30 s) returns expired leases, the recovery net
  beneath the drain;
* ``sweep_due_schedule`` (60 s) pops delayed work whose ``available_at`` has
  arrived, so the hourly backstop is not the only path for it;
* ``schedule_fanout_shard`` (fan-out interval, sharded) turns registered
  schedule families into outbox rows -- this is how Organization Knowledge's
  retention, graph-snapshot, reflection, consolidation and dreaming families are
  driven. Nothing else calls them;
* ``backstop_scan_shard`` (hourly, sharded) re-publishes lanes with due,
  unreleased rows, so a lost ready-queue message costs an hour rather than the
  work.

``command_center`` adds the alert-delivery dispatcher (5 min): an alert row that
was written but never transported is invisible until something sweeps it.

``licensing`` adds usage-reservation reconciliation (5 min): an expired
reservation that is never released holds quota against a tenant forever, so this
one is NOT behind an enable flag in this build.

THE SHARD COUNT IS A SETTING, AND IT IS THE ONLY VARIABLE
---------------------------------------------------------

``TASK_OUTBOX_CELL_SHARD_COUNT`` (default 1) multiplies the two sharded entries.
Each shard takes a single-flight lock, so extra shards parallelise the tenant
loop and cannot double-admit work. The count is bounded here rather than at the
call site: a count above :data:`MAX_CELL_SHARD_COUNT` is refused at start-up,
because beat would otherwise log and skip an entry, and a skipped fan-out shard
is silent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from celery.schedules import crontab

__all__ = [
    "BEAT_ENTRIES",
    "MAX_CELL_SHARD_COUNT",
    "BeatEntry",
    "BeatScheduleRefused",
    "audit_beat_schedule",
    "beat_schedule",
    "install_beat_schedule",
]

#: The largest shard count the two sharded entries may be configured with.
#: Raising it is a code change, so the bound cannot drift from the entries.
MAX_CELL_SHARD_COUNT = 64

DEFAULT_SHARD_COUNT = 1
DEFAULT_FANOUT_INTERVAL_MINUTES = 15
DEFAULT_SWEEP_INTERVAL_SECONDS = 30

#: Every task name a beat entry may name, with the argument shape it takes.
#: ``None`` means "no arguments". A sharded task takes ``(shard_index, shard_count)``.
BEAT_TASK_ARGUMENTS: Mapping[str, Optional[tuple[str, ...]]] = {
    "task_outbox.drain_registered_work": None,
    "task_outbox.sweep_expired_work": None,
    "task_outbox.sweep_due_schedule": None,
    "task_outbox.schedule_fanout_shard": ("shard_index", "shard_count"),
    "task_outbox.backstop_scan_shard": ("shard_index", "shard_count"),
    "command_center.tasks.dispatch_queued_alert_deliveries": None,
    "licensing.reconcile_usage_reservations": None,
}


class BeatScheduleRefused(ValueError):
    """An entry is undeclared, malformed, or would replace a different entry."""


@dataclass(frozen=True)
class BeatEntry:
    """One declared entry: the scheduler key, its task, its cadence and options."""

    name: str
    task: str
    schedule: Any
    args: tuple[Any, ...] = ()
    options: Mapping[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.options is None:
            object.__setattr__(self, "options", {})
        if self.task not in BEAT_TASK_ARGUMENTS:
            raise BeatScheduleRefused(f"{self.name}: undeclared beat task {self.task!r}")
        expected = BEAT_TASK_ARGUMENTS[self.task]
        if expected is None and self.args:
            raise BeatScheduleRefused(f"{self.name}: {self.task} takes no arguments")
        if expected is not None and len(self.args) != len(expected):
            raise BeatScheduleRefused(
                f"{self.name}: {self.task} takes {len(expected)} arguments, "
                f"the entry passes {len(self.args)}"
            )

    def as_schedule_entry(self) -> dict[str, Any]:
        entry: dict[str, Any] = {"task": self.task, "schedule": self.schedule}
        if self.args:
            entry["args"] = tuple(self.args)
        if self.options:
            entry["options"] = dict(self.options)
        return entry


def _declared_entries(
    *, shard_count: int, fanout_interval_minutes: int, sweep_interval_seconds: int
) -> tuple[BeatEntry, ...]:
    if isinstance(shard_count, bool) or not isinstance(shard_count, int) or shard_count <= 0:
        raise BeatScheduleRefused("TASK_OUTBOX_CELL_SHARD_COUNT must be a positive integer")
    if shard_count > MAX_CELL_SHARD_COUNT:
        raise BeatScheduleRefused(
            "TASK_OUTBOX_CELL_SHARD_COUNT exceeds beat_registry.MAX_CELL_SHARD_COUNT "
            f"({MAX_CELL_SHARD_COUNT}); raise that bound in the same change"
        )
    if (
        isinstance(fanout_interval_minutes, bool)
        or not isinstance(fanout_interval_minutes, int)
        or not 1 <= fanout_interval_minutes <= 60
    ):
        raise BeatScheduleRefused(
            "TASK_OUTBOX_FANOUT_INTERVAL_MINUTES must be an integer in [1, 60]; "
            "a crontab minute step outside that range would fire at the wrong cadence"
        )
    if (
        isinstance(sweep_interval_seconds, bool)
        or not isinstance(sweep_interval_seconds, int)
        or sweep_interval_seconds <= 0
    ):
        raise BeatScheduleRefused("TASK_OUTBOX_SWEEP_INTERVAL_SECONDS must be a positive integer")

    fanout_seconds = fanout_interval_minutes * 60
    entries = [
        BeatEntry(
            name="task-outbox-drain-every-5s",
            task="task_outbox.drain_registered_work",
            schedule=5.0,
            options={"expires": 4},
        ),
        BeatEntry(
            name="task-outbox-sweep-every-30s",
            task="task_outbox.sweep_expired_work",
            # One setting, because the segmented-task leases are derived from this
            # cadence (``task_outbox.lease_limits``) and the two must not drift.
            schedule=float(sweep_interval_seconds),
            options={"expires": max(sweep_interval_seconds - 5, 5)},
        ),
        BeatEntry(
            name="task-outbox-sweep-due-schedule-every-60s",
            task="task_outbox.sweep_due_schedule",
            schedule=60.0,
            options={"expires": 55},
        ),
        BeatEntry(
            name="dispatch-queued-alert-deliveries",
            task="command_center.tasks.dispatch_queued_alert_deliveries",
            schedule=300.0,
            options={"expires": 240},
        ),
        BeatEntry(
            name="usage-reservations-reconcile-every-5m",
            task="licensing.reconcile_usage_reservations",
            schedule=300.0,
            options={"expires": 240},
        ),
    ]
    for shard_index in range(shard_count):
        entries.append(
            BeatEntry(
                name=f"task-outbox-schedule-fanout-shard-{shard_index}",
                task="task_outbox.schedule_fanout_shard",
                schedule=crontab(minute=f"*/{fanout_interval_minutes}"),
                args=(shard_index, shard_count),
                options={"expires": max(fanout_seconds - 30, 30)},
            )
        )
        entries.append(
            BeatEntry(
                name=f"task-outbox-backstop-scan-shard-{shard_index}",
                task="task_outbox.backstop_scan_shard",
                schedule=crontab(minute=0),
                options={"expires": 3300},
                args=(shard_index, shard_count),
            )
        )
    return tuple(entries)


def _configured_shard_count() -> int:
    from django.conf import settings

    return int(getattr(settings, "TASK_OUTBOX_CELL_SHARD_COUNT", DEFAULT_SHARD_COUNT))


def _configured_fanout_minutes() -> int:
    from django.conf import settings

    return int(
        getattr(settings, "TASK_OUTBOX_FANOUT_INTERVAL_MINUTES", DEFAULT_FANOUT_INTERVAL_MINUTES)
    )


def _configured_sweep_seconds() -> int:
    from django.conf import settings

    return int(
        getattr(settings, "TASK_OUTBOX_SWEEP_INTERVAL_SECONDS", DEFAULT_SWEEP_INTERVAL_SECONDS)
    )


def _entries() -> tuple[BeatEntry, ...]:
    return _declared_entries(
        shard_count=_configured_shard_count(),
        fanout_interval_minutes=_configured_fanout_minutes(),
        sweep_interval_seconds=_configured_sweep_seconds(),
    )


def beat_schedule() -> dict[str, dict[str, Any]]:
    """The ``app.conf.beat_schedule`` mapping for this process's settings."""

    return {entry.name: entry.as_schedule_entry() for entry in _entries()}


def install_beat_schedule(app: Any = None) -> dict[str, dict[str, Any]]:
    """Merge the declared entries into the running Celery app's beat schedule.

    Called from :meth:`task_outbox.apps.TaskOutboxConfig.ready`, which every
    process that loads Django reaches -- the worker, the beat process and the web
    process alike -- so the schedule exists wherever beat is started and nowhere
    needs it hand-copied into settings.

    A CONFLICTING KEY IS REFUSED. Re-installing an identical entry is a no-op
    (app-ready can run more than once in tests), but two different entries under
    one name would mean one of them silently never runs. There is no silent
    overwrite here, and no merge order to reason about.
    """

    if app is None:
        from celery import current_app

        app = current_app

    desired = beat_schedule()
    existing = dict(app.conf.beat_schedule or {})
    for name, entry in desired.items():
        current = existing.get(name)
        if current is not None and current != entry:
            raise BeatScheduleRefused(
                f"{name}: a different beat entry is already installed for this name; "
                "refusing to replace it"
            )
        existing[name] = entry
    app.conf.beat_schedule = existing
    return existing


def audit_beat_schedule(app: Any = None) -> list[str]:
    """Every divergence between the installed schedule and the declaration.

    A read, for a health check or a test: an entry that is missing, that names an
    undeclared task, or that disagrees with the declaration is reported. An EXTRA
    entry is reported too -- a schedule entry nobody declared is exactly the
    kind of thing that fires forever without an owner.
    """

    if app is None:
        from celery import current_app

        app = current_app

    declared = beat_schedule()
    installed = dict(app.conf.beat_schedule or {})
    problems: list[str] = []
    for name, entry in declared.items():
        if name not in installed:
            problems.append(f"{name}: declared but not installed")
        elif installed[name] != entry:
            problems.append(f"{name}: installed entry disagrees with the declaration")
    for name in installed:
        if name not in declared:
            problems.append(f"{name}: installed but not declared")
    return sorted(problems)
