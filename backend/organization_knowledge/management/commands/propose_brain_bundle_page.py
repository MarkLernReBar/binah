"""Plan or propose exactly one curated page correction."""
import json

from django.core.management.base import CommandError
from organization_knowledge.brain_bundle import BrainBundleError, load_bundle
from organization_knowledge.brain_bundle_reconcile import reconcile_page
from tenancy.management.tenant_command import TenantScopedCommand


class Command(TenantScopedCommand):
    help = "Propose one curated bundle page correction for administrator review."

    def add_tenant_arguments(self, parser):
        for name in ("org-slug", "client", "slug", "page-id", "actor-ref", "expected-body-sha256"):
            parser.add_argument(f"--{name}", required=True)
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--diff-hash", default="")
        parser.add_argument("--json", action="store_true")

    def handle_tenant(self, *args, tenant_db_alias=None, **options):
        organization = self.resolve_organization(options)
        if organization.slug != options["org_slug"]:
            raise CommandError("org-slug does not match bound organization")
        try:
            bundle = load_bundle(options["client"])
        except BrainBundleError as exc:
            raise CommandError(str(exc)) from exc
        receipt = reconcile_page(organization=organization, bundle=bundle, slug=options["slug"],
            page_id=options["page_id"], actor_ref=options["actor_ref"],
            expected_body_sha256=options["expected_body_sha256"], apply=options["apply"],
            diff_hash=options["diff_hash"])
        self.stdout.write(json.dumps(receipt, sort_keys=True))
        if receipt["state"] == "blocked" and options["apply"]:
            raise CommandError(receipt["reason"])
