"""Daily report of judge activity on the knowledge read path (PRD Section 8).

Aggregates judged vs skipped reads, skip-reason counts, p50/p95 judge
latency, tokens and estimated cost from the receipt ``judge`` blocks for
``resolve`` and ``operational_context``. Article, core-pack and export counts
belong to later slices and are reported as not yet instrumented.

``--organization`` (required) scopes the report to one org: the read is
tenant-bound, through the scoped manager with the tenant context bound.
A cross-organization console rollup is a separate, separately-reviewed
surface, not this command. ``--hours`` sets the lookback window (default 24).
"""

from __future__ import annotations

import json
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from ...judgment_health import judge_report


class Command(BaseCommand):
    help = "Report judged vs skipped knowledge reads, latency and cost from receipts"

    def add_arguments(self, parser):
        parser.add_argument(
            "--organization",
            required=True,
            help="Organization id to report on (required; the read is tenant-bound)",
        )
        parser.add_argument(
            "--hours",
            type=int,
            default=24,
            help="Lookback window in hours (default 24)",
        )
        parser.add_argument(
            "--out",
            default="",
            help="Optional path to also write the JSON result",
        )

    def handle(self, *args, **options):
        hours = max(1, int(options["hours"]))
        since = timezone.now() - timedelta(hours=hours)
        report = judge_report(
            organization_id=str(options["organization"]).strip(),
            since=since,
        )
        rendered = json.dumps(report, indent=2, sort_keys=True)
        out_path = str(options["out"] or "").strip()
        if out_path:
            with open(out_path, "w") as handle:
                handle.write(rendered + "\n")
            self.stdout.write(f"artifact written to {out_path}")
        self.stdout.write(rendered)
