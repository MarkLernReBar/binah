import json

from django.core.management.base import BaseCommand

from licensing.health import usage_reconciliation_health


class Command(BaseCommand):
    help = "Report usage reconciliation checkpoint, backlog, and schedule health."

    def add_arguments(self, parser):
        parser.add_argument("--json", action="store_true")
        parser.add_argument("--ci", action="store_true")

    def handle(self, *args, **options):
        payload = usage_reconciliation_health()
        if options["json"]:
            self.stdout.write(json.dumps(payload, indent=2, sort_keys=True))
        else:
            self.stdout.write(
                f"healthy={str(payload['healthy']).lower()} "
                f"checkpoint={payload['checkpoint']['status']} "
                f"expired={payload['reservations']['expired_pre_execution']} "
                f"ambiguous={payload['reservations']['ambiguous_started']}"
            )
        if options["ci"] and not payload["healthy"]:
            raise SystemExit(1)
