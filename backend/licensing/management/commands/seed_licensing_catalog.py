from django.core.management.base import BaseCommand

from licensing.catalog import seed_licensing_catalog


class Command(BaseCommand):
    help = "Seed or refresh the default licensing catalog and standard plan version."

    def handle(self, *args, **options):
        version = seed_licensing_catalog()
        self.stdout.write(
            self.style.SUCCESS(f"Seeded licensing catalog: {version.plan.slug} v{version.version}")
        )
