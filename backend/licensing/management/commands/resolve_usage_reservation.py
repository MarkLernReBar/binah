from django.core.management.base import BaseCommand, CommandError

from licensing.models import UsageEvent
from licensing.services import resolve_usage_reservation


class Command(BaseCommand):
    help = "Resolve one ambiguous usage reservation from a provider or trace receipt."

    def add_arguments(self, parser):
        parser.add_argument("event_id")
        parser.add_argument("--outcome", choices=["committed", "failed"], required=True)
        parser.add_argument("--receipt", required=True)
        parser.add_argument("--quantity", type=int)

    def handle(self, *args, **options):
        try:
            event = resolve_usage_reservation(
                options["event_id"],
                outcome=options["outcome"],
                receipt=options["receipt"],
                quantity=options["quantity"],
            )
        except (UsageEvent.DoesNotExist, ValueError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS(f"event={event.id} outcome={event.outcome}"))
