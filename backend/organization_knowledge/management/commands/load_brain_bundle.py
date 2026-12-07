"""Plan (default) or apply the frozen Brain bundle for one client.

The bundle is the product-path Brain migration frozen as data
(``migration/fixtures/<client>/brain_bundle.yaml``). This command compares it with one
organization's current Brain by slug and, with the hash the dry run printed, writes every
missing page, claim and link as a **proposal**. Acceptance is an organization
administrator's act in the review queue; nothing here accepts anything.

Dry run is the default. ``--apply`` is refused without ``--diff-hash``, is refused when
the hash no longer matches, and is refused when any slug already exists with different
content. The hash you applied with is stale the moment the write lands, because it covers
each slug's status and the write moves every new slug to ``proposed``; an unchanged second
apply therefore needs the hash a fresh dry run prints, and writes nothing with it.

Usage::

    python manage.py load_brain_bundle --org-id <uuid> --client <client>
    python manage.py load_brain_bundle --org-id <uuid> --client <client> \
        --apply --diff-hash <sha256 from the dry run>
"""

from __future__ import annotations

import json

from django.core.management.base import CommandError

from organization_knowledge import brain_bundle
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import clear_current_organization, set_current_organization_id
from tenancy.management.tenant_command import TenantScopedCommand
from tenancy.rls import tenant_database_unit_if_unbound


class Command(TenantScopedCommand):
    help = (
        "Plan (default) or apply the frozen product-path Brain bundle for one client: "
        "pages, claims and links as proposals that an administrator still has to accept."
    )

    def add_tenant_arguments(self, parser) -> None:
        parser.add_argument(
            "--client",
            required=True,
            help="Client slug naming the fixture (migration/fixtures/<client>/brain_bundle.yaml)",
        )
        parser.add_argument(
            "--org-slug",
            default=None,
            help="Cross-check only: the slug of the organization the tenant selector bound",
        )
        parser.add_argument(
            "--bundle",
            default="",
            help="Read this bundle file instead of the packaged fixture (regeneration diff)",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write the proposals. Requires --diff-hash from the dry run",
        )
        parser.add_argument(
            "--diff-hash",
            default="",
            help="The diff_hash the dry run printed; --apply is refused without it",
        )
        parser.add_argument("--json", action="store_true", help="Print one JSON object")

    def handle_tenant(self, *args, tenant_db_alias=None, **options) -> None:
        organization = self.resolve_organization(options)
        bound_slug = (options.get("org_slug") or "").strip()
        if bound_slug and bound_slug != organization.slug:
            raise CommandError(
                f"--org-slug {bound_slug!r} does not match the bound organization "
                f"({organization.slug!r}). Nothing ran."
            )
        client = (options["client"] or "").strip()
        try:
            bundle = brain_bundle.load_bundle(
                client, path=(options["bundle"] or "").strip() or None
            )
        except brain_bundle.BrainBundleError as exc:
            raise CommandError(f"{exc.code}: {exc}") from exc
        review_hash = (options["diff_hash"] or "").strip()
        if options["apply"] and not review_hash:
            raise CommandError(
                "--apply requires the --diff-hash the dry run printed; nothing was written"
            )
        set_current_organization_id(organization.id)
        try:
            # The unit binds ``app.org_id`` for the walk: on a cell whose role is
            # ``cc_app`` an org-scoped read without it raises UnboundOrgReadError, and a
            # one-off task has no ambient context to borrow (same seam as
            # ``seed_client_corpus`` and ``measure_brain_reads``).
            with tenant_database_unit_if_unbound(
                str(organization.id), using=current_tenant_db_alias()
            ):
                if options["apply"]:
                    receipt = self._apply(bundle, organization, review_hash)
                else:
                    receipt = self._plan(bundle, organization)
        except brain_bundle.BrainBundleError as exc:
            raise CommandError(f"{exc.code}: {exc}") from exc
        finally:
            clear_current_organization()
        self._emit(receipt, options["json"])

    # -- dry run ---------------------------------------------------------

    def _plan(self, bundle: brain_bundle.BrainBundle, organization) -> dict:
        plan = brain_bundle.plan_bundle(bundle, organization=organization)
        if plan.conflicts:
            details = "; ".join(
                f"{item.slug} ({item.reason or item.state})" for item in plan.conflicts[:10]
            )
            raise brain_bundle.BrainBundleConflict(
                f"{len(plan.conflicts)} slug(s) already exist with different content: {details}; "
                "reconcile them before loading"
            )
        if plan.link_conflicts:
            raise brain_bundle.BrainBundleConflict(
                f"{len(plan.link_conflicts)} link(s) already exist with a different predicate: "
                + "; ".join(plan.link_conflicts[:5])
            )
        return {
            "mode": "dry_run",
            "client": bundle.client,
            "digest": bundle.digest,
            "organization": organization.slug,
            "organization_id": str(organization.id),
            "pages": len(bundle.pages),
            "links": len(bundle.links),
            "legacy_page_types": list(bundle.legacy_page_types),
            "counts": plan.counts,
            "links_missing": plan.links_missing,
            "links_present": plan.links_present,
            "link_conflicts": list(plan.link_conflicts),
            "by_type": dict(plan.counts_by_type),
            "by_group": dict(plan.counts_by_group),
            "page_status_in_bundle": dict(bundle.counts_by_status),
            "next_step": plan.next_step_line,
            "diff_hash": plan.diff_hash,
            "applied_any_write": False,
        }

    # -- apply -----------------------------------------------------------

    def _apply(self, bundle: brain_bundle.BrainBundle, organization, review_hash: str) -> dict:
        receipt = brain_bundle.apply_bundle(
            bundle, organization=organization, expected_diff_hash=review_hash
        )
        return {
            "mode": "apply",
            "client": bundle.client,
            "digest": bundle.digest,
            "organization": organization.slug,
            "applied_any_write": True,
            **receipt,
        }

    # -- output ----------------------------------------------------------

    def _emit(self, receipt: dict, as_json: bool) -> None:
        if as_json:
            self.stdout.write(json.dumps(receipt, sort_keys=True))
            return
        lines = [
            "BRAIN BUNDLE LOAD ({})".format(
                "apply" if receipt["mode"] == "apply" else "dry run"
            ),
            f"client={receipt['client']} digest={receipt['digest']}",
            f"organization={receipt['organization']} ({receipt['organization_id']})",
        ]
        if receipt["mode"] == "dry_run":
            counts = receipt["counts"]
            lines.extend(
                [
                    f"pages={receipt['pages']} links={receipt['links']} "
                    f"legacy_page_types={','.join(receipt['legacy_page_types']) or 'none'}",
                    f"new={counts['new']} identical={counts['identical']} "
                    f"conflicting={counts['conflicting']} links_missing={receipt['links_missing']} "
                    f"links_present={receipt['links_present']}",
                    "by type: " + self._counts_line(receipt["by_type"]),
                    "by group: " + self._counts_line(receipt["by_group"]),
                    "page status in bundle: "
                    + self._counts_line(receipt["page_status_in_bundle"]),
                    receipt["next_step"],
                    f"diff_hash={receipt['diff_hash']}",
                    "Re-run with --apply --diff-hash <the line above> to write these proposals.",
                ]
            )
        else:
            lines.extend(
                [
                    f"pages_created={receipt['pages_created']} "
                    f"claims_created={receipt['claims_created']} "
                    f"links_created={receipt['links_created']} "
                    f"pages_unchanged={receipt['pages_unchanged']}",
                    receipt["next_step"],
                ]
            )
        self.stdout.write("\n".join(lines))

    @staticmethod
    def _counts_line(counts: dict) -> str:
        return " ".join(f"{key}={value}" for key, value in sorted(counts.items())) or "none"
