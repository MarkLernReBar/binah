"""Run a Brain migration from a contract file.

Usage:
    python manage.py run_brain_migration --contract /path/to/contract.yaml --org-slug acme
    python manage.py run_brain_migration --contract /path/to/contract.yaml --org-slug acme --dry-run
"""

from __future__ import annotations

from django.db import transaction
from tenancy.context import organization_scope
from users.access_roles import organization_bound

from django.core.management.base import BaseCommand, CommandError

from organization_knowledge.migration.contract import ContractError, load_contract
from organization_knowledge.migration.runner import BrainMigration
from users.models import Organization


class Command(BaseCommand):
    help = "Run a Brain migration from a contract file"

    def add_arguments(self, parser):
        parser.add_argument("--contract", required=True, help="Path to migration contract YAML")
        parser.add_argument("--org-slug", required=True, help="Organization slug")
        parser.add_argument("--dry-run", action="store_true", help="Report without writing")

    def handle(self, *args, **options):
        try:
            contract = load_contract(options["contract"])
        except ContractError as e:
            raise CommandError(f"Contract error: {e}")

        try:
            org = Organization.objects.get(slug=options["org_slug"])
        except Organization.DoesNotExist:
            raise CommandError(f"Organization not found: {options['org_slug']}")

        migration = BrainMigration(contract, org, dry_run=options["dry_run"])
        try:
            with transaction.atomic(), organization_scope(organization=org), organization_bound(org.pk):
                migration.run()
                if options["dry_run"]:
                    transaction.set_rollback(True)
        except ContractError as error:
            raise CommandError(str(error)) from error
