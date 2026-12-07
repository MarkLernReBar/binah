"""Backfill roles on Brain pages from structured signals. Dry run unless ``--apply``.

Each organization page gets one role entry:

* ``self`` when its name is the organization's own name (accepted);
* ``competitor`` when it is named in the tenant's competitor records
  (``content.Competitor`` name, slug or alias), or when an operator names its slug with
  ``--competitor`` (accepted; the entry records which signal gave it);
* ``unknown`` (proposed, so it never serves a read) for everyone else, until a person
  decides it in the Brain.

Nothing here reads a page body. The command only adds or proposes. A page that already has
an accepted role is never changed, and a page a person decided is never touched. When a
competitor record goes away, the role stays and the command says so. A second run writes
nothing, with the same flags or without them. The command creates no row and removes none;
it adds to the nullable ``roles`` column on pages that already exist, and keeps the old
entries as history.

Name the tenant with ``--org-id`` or ``--tenant``::

    python manage.py backfill_brain_roles --org-id <uuid>
    python manage.py backfill_brain_roles --org-id <uuid> --competitor <slug> --apply
"""

from __future__ import annotations

from django.conf import settings
from django.core.management.base import CommandError
from django.db import connections, transaction

from organization_knowledge import brain_roles
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import clear_current_organization, set_current_organization_id
from tenancy.management.tenant_command import TenantScopedCommand
from tenancy.rls import bind_organization_session


class Command(TenantScopedCommand):
    help = (
        "Backfill Brain page roles from structured signals (self page, competitor records, "
        "operator-named slugs). Dry run unless --apply."
    )

    def add_tenant_arguments(self, parser):
        parser.add_argument(
            "--org-slug",
            default=None,
            help="Cross-check only: the slug of the organization the tenant selector bound.",
        )
        parser.add_argument(
            "--competitor",
            action="append",
            default=[],
            metavar="SLUG",
            help="A page slug an operator confirms as a competitor. Repeat for several.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write the roles. Without this flag the command only prints the plan.",
        )

    def handle_tenant(self, *args, tenant_db_alias=None, **options):
        organization = self.resolve_organization(options)
        slug = (options.get("org_slug") or "").strip()
        if slug and slug != organization.slug:
            raise CommandError(
                f"--org-slug {slug!r} does not match the bound organization "
                f"({organization.slug!r}). Nothing ran."
            )
        alias = current_tenant_db_alias()
        apply = bool(options["apply"])
        set_current_organization_id(organization.id)
        try:
            with transaction.atomic(using=alias):
                if (
                    connections[alias].vendor == "postgresql"
                    and getattr(settings, "TENANT_RLS_ENABLED", False)
                    and not bind_organization_session(str(organization.id), using=alias)
                ):
                    raise CommandError("database organization scope could not be bound")
                plan = brain_roles.plan_backfill(
                    organization, operator_competitor_slugs=options["competitor"]
                )
                written = brain_roles.apply_backfill(organization, plan, using=alias) if apply else 0
        finally:
            clear_current_organization()
        mode = "APPLIED" if apply else "DRY RUN (nothing written)"
        self.stdout.write(f"{mode}: organization {organization.slug} ({organization.id})")
        for change in plan.changes:
            self.stdout.write(
                f"  {change['slug']}: {change['role']} [{change['status']}]"
                + (f" from {change['source_ref']}" if change["source_ref"] else "")
            )
        counts = ", ".join(f"{role} {n}" for role, n in sorted(plan.counts().items())) or "none"
        self.stdout.write(
            f"pages to change: {len(plan.changes)} ({counts}); unchanged {plan.unchanged}; "
            f"decided by a person {plan.protected}; role kept {plan.kept}; "
            f"not role-bearing {plan.skipped}; written {written}"
        )
        for gone in plan.signal_gone:
            self.stdout.write(f"  {gone}: the record that gave this role is gone; the role is kept")
        unmatched = sorted(set(options["competitor"]) - {c["slug"] for c in plan.changes} - self._known(plan, options))
        for slug in unmatched:
            self.stderr.write(f"warning: --competitor {slug!r} matched no organization page")

    @staticmethod
    def _known(plan, options) -> set[str]:
        """Slugs already carrying the operator role, so a re-run does not warn about them."""

        from organization_knowledge.models import BrainPage

        wanted = set(options["competitor"])
        if not wanted:
            return set()
        return {
            page.slug
            for page in BrainPage.all_objects.filter(
                organization_id=plan.organization_id, slug__in=wanted
            )
            if any(
                isinstance(e, dict) and e.get("role") == "competitor" and e.get("status") == "accepted"
                for e in (page.roles or [])
            )
        }
