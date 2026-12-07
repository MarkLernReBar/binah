"""Health check for the Jev judge read path (PRD Section 8).

One canned query with a known answer. Default mode is mocked (scripted
transport, no key, safe in CI); ``--live`` sends the same canned state to the
real decision service with the configured key and reports honestly. Exits
non-zero when the plumbing does not deliver the known answer.
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from ...judgment_health import health_check


class Command(BaseCommand):
    help = "Run the canned Jev judge health check (mocked by default, --live for real)"

    def add_arguments(self, parser):
        parser.add_argument(
            "--live",
            action="store_true",
            help="Call the real decision service with the configured key",
        )
        parser.add_argument(
            "--out",
            default="",
            help="Optional path to also write the JSON result",
        )

    def handle(self, *args, **options):
        result = health_check(live=bool(options["live"]))
        rendered = json.dumps(result, indent=2, sort_keys=True)
        out_path = str(options["out"] or "").strip()
        if out_path:
            with open(out_path, "w") as handle:
                handle.write(rendered + "\n")
            self.stdout.write(f"artifact written to {out_path}")
        self.stdout.write(rendered)
        if not result.get("ok"):
            reason = result.get("skip_reason") or "unknown"
            raise CommandError(
                f"judge health check failed (mode={result.get('mode')}, reason={reason})"
            )
