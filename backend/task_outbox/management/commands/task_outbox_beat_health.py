"""Fail unless the running beat schedule matches this product's declaration.

THE CHECK IS THE DECLARATION. This product has no database scheduler, so the
question "is beat healthy" has two halves and both are answered from code:

* the INSTALLED schedule on the running Celery app must equal
  ``task_outbox.beat_registry``'s declaration -- an entry that is missing, that
  names an undeclared task, that disagrees with its declared cadence or argument
  shape, or that nobody declared at all is a failure. That last case is the one a
  local reading misses: an entry left in ``beat_schedule`` by a process that
  patched the conf itself keeps firing forever with no owner.
* every declared entry must name a task this process actually registered, because
  an entry pointing at an unregistered task fails on EVERY fire, and the only
  symptom is a schedule that never runs.

``--max-age-seconds`` is accepted for compatibility with the deployed healthcheck
command line and is used only for the LOUDNESS line below: this build keeps no
row of "last run", so a staleness claim would be invented. Where a result backend
is configured, ``--require-recent-results`` checks the most recent result of each
beat-driven task instead, which is a real observation rather than a proxy.
"""

from __future__ import annotations

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from task_outbox.beat_registry import audit_beat_schedule, beat_schedule


class Command(BaseCommand):
    help = (
        "Check that the installed Celery beat schedule matches task_outbox's "
        "declaration and that every declared task is registered."
    )

    def add_arguments(self, parser):
        parser.add_argument("--max-age-seconds", type=int, default=90)
        parser.add_argument(
            "--require-recent-results",
            action="store_true",
            help=(
                "Also require a result no older than --max-age-seconds for each "
                "beat-driven task. Needs a configured Celery result backend."
            ),
        )

    def handle(self, *args, **options):
        max_age_seconds = options["max_age_seconds"]
        if max_age_seconds <= 0:
            raise CommandError("max-age-seconds must be positive")

        failures = list(audit_beat_schedule())

        from celery import current_app

        declared = beat_schedule()
        # IMPORT THE MODULES THE DECLARATION NAMES, BEFORE ASKING WHAT IS
        # REGISTERED. A beat container has already autodiscovered; a management
        # command has not, and a check that reports "not registered" for every
        # task because it never looked is worse than no check. The module path IS
        # the task name minus its last segment -- ``task_outbox.drain_registered_work``
        # lives in ``task_outbox/tasks.py`` via an explicit ``name=``, so the
        # mapping is not derivable; what IS derivable is nothing better, so the
        # import is attempted per module and a failed import becomes a named
        # failure rather than a silent "unregistered".
        import importlib

        for module_name in ("task_outbox.tasks", "task_outbox.dispatcher",
                            "command_center.tasks", "licensing.tasks"):
            try:
                importlib.import_module(module_name)
            except Exception as exc:  # noqa: BLE001 - reported as a health failure
                failures.append(f"{module_name}: could not import ({type(exc).__name__})")

        registered = set(current_app.tasks)
        for name, entry in declared.items():
            if entry["task"] not in registered:
                failures.append(f"{name}: task {entry['task']} is not registered in this process")

        if options["require_recent_results"]:
            cutoff = timezone.now() - timedelta(seconds=max_age_seconds)
            for name, entry in declared.items():
                task_id = getattr(current_app.backend, "get_last_run", None)
                if task_id is None:
                    failures.append(
                        f"{name}: --require-recent-results needs a result backend that "
                        "records the last run"
                    )
                    break
                result = current_app.AsyncResult(task_id(entry["task"]))
                finished = result.date_done
                if finished is None or finished < cutoff:
                    failures.append(f"{name}: no recent result")

        if failures:
            raise CommandError("task-outbox beat unhealthy: " + ", ".join(failures))
        self.stdout.write(
            self.style.SUCCESS(f"task-outbox beat healthy ({len(declared)} declared entries)")
        )
