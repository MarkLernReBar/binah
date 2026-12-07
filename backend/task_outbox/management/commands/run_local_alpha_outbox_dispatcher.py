"""Run the local-only outbox publisher used by the managed Alpha runtime."""

from __future__ import annotations

import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from task_outbox.lease_limits import TASK_OUTBOX_SWEEP_INTERVAL_SECONDS
from task_outbox.tasks import drain_registered_work, sweep_expired_registered_work

#: Seconds between lease-recovery passes. Equal to the deployed beat entry
#: ``task-outbox-sweep-every-30s``. The local runtime runs no Celery beat, so
#: this loop is the ONLY thing that returns an expired RELEASED ticket to
#: pending. Without it, a ticket whose worker failed before its claim (for
#: example a refused database connection) stays RELEASED forever, holds a lane
#: capacity slot, and its research child holds an admission slot.
DEFAULT_SWEEP_INTERVAL_SECONDS = TASK_OUTBOX_SWEEP_INTERVAL_SECONDS


class _LocalSilentMetricSink:
    async def emit(self, _points) -> None:
        return None


class Command(BaseCommand):
    help = "Publish only the named tenant's TaskOutbox work for the local Alpha runtime."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--confirm-local", action="store_true")
        parser.add_argument("--org-slug", default="localhost")
        parser.add_argument("--interval", type=float, default=1.0)
        parser.add_argument(
            "--sweep-interval",
            type=float,
            default=DEFAULT_SWEEP_INTERVAL_SECONDS,
        )
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options) -> None:
        if not settings.DEBUG:
            raise CommandError("Local Alpha outbox dispatch requires DEBUG=True")
        if not options["confirm_local"]:
            raise CommandError("--confirm-local is required")
        org_slug = str(options["org_slug"] or "").strip().lower()
        # --org-slug names the ONE tenant the local Alpha runtime is configured
        # for (dev_harness/local_alpha_runtime_config.toml), which is not
        # necessarily the old `localhost` demo org (X-01). Locality is enforced
        # by DEBUG + --confirm-local; the drain stays confined to one slug.
        if not org_slug:
            raise CommandError("--org-slug is required")
        interval = float(options["interval"])
        if not 0.2 <= interval <= 60:
            raise CommandError("--interval must be between 0.2 and 60 seconds")
        sweep_interval = float(options["sweep_interval"])
        if not 1 <= sweep_interval <= 600:
            raise CommandError("--sweep-interval must be between 1 and 600 seconds")

        metric_sink = _LocalSilentMetricSink()
        self.stdout.write("local-alpha-outbox-dispatcher ready", ending="\n")
        self.stdout.flush()
        next_sweep_at = 0.0
        while True:
            now = time.monotonic()
            if now >= next_sweep_at:
                # Sweep BEFORE the drain so a recovered ticket is released in
                # this same pass. Same slug confinement as the drain.
                sweep_expired_registered_work(organization_slugs=(org_slug,))
                next_sweep_at = now + sweep_interval
            drain_registered_work(
                organization_slugs=(org_slug,),
                metric_sink=metric_sink,
            )
            if options["once"]:
                return
            time.sleep(interval)
