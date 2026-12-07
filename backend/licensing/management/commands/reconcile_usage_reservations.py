import json

from django.core.management.base import BaseCommand

from licensing.reconciliation import run_usage_reconciliation


class Command(BaseCommand):
    help = "Release expired usage reservations that never started provider execution."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=500)
        parser.add_argument("--json", action="store_true")

    def handle(self, *args, **options):
        result = run_usage_reconciliation(limit=options["limit"])
        if options["json"]:
            self.stdout.write(json.dumps(result, sort_keys=True))
            return
        self.stdout.write(
            self.style.SUCCESS(
                f"status={result['status']} released={result['released']}"
            )
        )
