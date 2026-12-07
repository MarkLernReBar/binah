"""The beat plan is declared, installable, and refuses to drift.

This product has no database scheduler, so ``app.conf.beat_schedule`` IS the
schedule. Three failures follow from that and each has its own test:

* an entry naming a task nobody declared -- the case a config edit makes;
* two different entries under one name, where one silently never runs;
* a shard count the entries cannot express, where beat would log and skip.
"""

from __future__ import annotations

import pytest
from celery import Celery

from task_outbox.beat_registry import (
    BEAT_TASK_ARGUMENTS,
    MAX_CELL_SHARD_COUNT,
    BeatEntry,
    BeatScheduleRefused,
    audit_beat_schedule,
    beat_schedule,
    install_beat_schedule,
)


def _app() -> Celery:
    return Celery("binah-beat-registry-test")


def test_the_declared_schedule_covers_the_outbox_and_alert_paths() -> None:
    schedule = beat_schedule()

    tasks = {entry["task"] for entry in schedule.values()}
    assert "task_outbox.drain_registered_work" in tasks
    assert "task_outbox.sweep_expired_work" in tasks
    assert "task_outbox.schedule_fanout_shard" in tasks
    assert "task_outbox.backstop_scan_shard" in tasks
    assert "command_center.tasks.dispatch_queued_alert_deliveries" in tasks
    assert "licensing.reconcile_usage_reservations" in tasks

    # Every declared task must be a task this module also declared an argument
    # shape for; an entry for an undeclared task is refused at construction.
    assert tasks <= set(BEAT_TASK_ARGUMENTS)


def test_installing_is_idempotent_and_audits_clean() -> None:
    app = _app()

    install_beat_schedule(app)
    install_beat_schedule(app)

    assert audit_beat_schedule(app) == []


def test_a_conflicting_entry_under_the_same_name_is_refused() -> None:
    app = _app()
    install_beat_schedule(app)
    app.conf.beat_schedule = {
        **dict(app.conf.beat_schedule),
        "task-outbox-drain-every-5s": {
            "task": "task_outbox.sweep_expired_work",
            "schedule": 5.0,
        },
    }

    with pytest.raises(BeatScheduleRefused):
        install_beat_schedule(app)


def test_audit_reports_a_missing_and_an_undeclared_entry() -> None:
    app = _app()
    install_beat_schedule(app)
    schedule = dict(app.conf.beat_schedule)
    schedule.pop("task-outbox-drain-every-5s")
    schedule["an-entry-nobody-declared"] = {
        "task": "task_outbox.drain_registered_work",
        "schedule": 1.0,
    }
    app.conf.beat_schedule = schedule

    problems = audit_beat_schedule(app)

    assert any("task-outbox-drain-every-5s" in problem for problem in problems)
    assert any("an-entry-nobody-declared" in problem for problem in problems)


def test_a_sharded_entry_declares_its_arguments() -> None:
    entry = BeatEntry(
        name="task-outbox-schedule-fanout-shard-0",
        task="task_outbox.schedule_fanout_shard",
        schedule=60.0,
        args=(0, 1),
    )

    assert entry.as_schedule_entry()["args"] == (0, 1)


def test_an_entry_for_an_undeclared_task_is_refused() -> None:
    with pytest.raises(BeatScheduleRefused):
        BeatEntry(name="x", task="nobody.declared_this", schedule=1.0)


def test_an_entry_with_the_wrong_argument_count_is_refused() -> None:
    with pytest.raises(BeatScheduleRefused):
        BeatEntry(
            name="task-outbox-schedule-fanout-shard-0",
            task="task_outbox.schedule_fanout_shard",
            schedule=60.0,
            args=(0,),
        )


def test_a_shard_count_beyond_the_declared_bound_is_refused(settings) -> None:
    settings.TASK_OUTBOX_CELL_SHARD_COUNT = MAX_CELL_SHARD_COUNT + 1

    with pytest.raises(BeatScheduleRefused):
        beat_schedule()
