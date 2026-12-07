"""Plan (default) or apply the stage-1 difference between the packaged bundle and a live Brain.

``load_brain_bundle`` loads a bundle into an organization that does not have one, and refuses
by design when a slug already exists with different content. This command is the second half of
that lane: it compares the packaged bundle with an organization that already holds one and
writes the part of the difference that belongs to the machine — new pages, in-place changes to
drafts nobody has decided, and the bundle's links. Nothing here accepts, dismisses or deletes
anything.

A page a person owns — an accepted page whose content the bundle changed, a page the bundle
dropped that a person accepted, a draft carrying a decision, a revision, or another writer's
``author_ref`` — is reported as ``requires_stage2`` and ``--apply`` refuses the whole run
before writing: a change to a person's knowledge is a proposal a person decides.

Dry run is the default. ``--apply`` is refused without ``--diff-hash``, is refused when the hash
no longer matches, and is refused while any page needs a stage-2 decision.

Usage::

    python manage.py propose_brain_bundle_delta --org-id <uuid> --client <client>
    python manage.py propose_brain_bundle_delta --org-id <uuid> --client <client> \\
        --apply --diff-hash <sha256 from the dry run>
"""

from __future__ import annotations

import json

from django.core.management.base import CommandError

from organization_knowledge import brain_bundle, brain_bundle_delta
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import clear_current_organization, set_current_organization_id
from tenancy.management.tenant_command import TenantScopedCommand
from tenancy.rls import tenant_database_unit_if_unbound


class Command(TenantScopedCommand):
    help = (
        "Plan (default) or apply the stage-1 difference between the packaged Brain bundle and "
        "this organization's Brain: new pages, in-place draft changes and links."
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
            help="Write the pages, draft changes and links. Requires --diff-hash from the dry run",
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
            # The unit binds ``app.org_id`` for the walk: a one-off task has no ambient
            # context to borrow (same seam as ``load_brain_bundle``).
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
        plan = brain_bundle_delta.plan_delta(bundle, organization=organization)
        return {
            "mode": "dry_run",
            "client": bundle.client,
            "digest": bundle.digest,
            "organization": organization.slug,
            "organization_id": str(organization.id),
            "pages": len(bundle.pages),
            "links": len(bundle.links),
            "counts": plan.counts,
            "changes": [row.as_dict() for row in plan.rows if row.actionable],
            "states": [row.as_dict() for row in plan.rows if not row.actionable],
            "supersessions": {
                new: list(olds) for new, olds in sorted(plan.supersessions.items())
            },
            "retire_unnamed": list(plan.retire_unnamed),
            "claims_not_in_bundle": plan.claims_not_in_bundle,
            "link_conflicts": list(plan.link_conflicts),
            "next_step": plan.next_step_line,
            "diff_hash": plan.diff_hash,
            "applied_any_write": False,
        }

    # -- apply -----------------------------------------------------------

    def _apply(self, bundle: brain_bundle.BrainBundle, organization, review_hash: str) -> dict:
        receipt = brain_bundle_delta.apply_delta(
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
            "BRAIN BUNDLE DELTA ({})".format(
                "apply" if receipt["mode"] == "apply" else "dry run"
            ),
            f"client={receipt['client']} digest={receipt['digest']}",
            f"organization={receipt['organization']}",
        ]
        if receipt["mode"] == "dry_run":
            lines.append(f"pages={receipt['pages']} links={receipt['links']}")
            lines.append("actions: " + self._counts_line(receipt["counts"]))
            for row in receipt["changes"][:40]:
                lines.append("  " + self._row_line(row))
            if len(receipt["changes"]) > 40:
                lines.append(f"  … {len(receipt['changes']) - 40} more in --json")
            for row in [state for state in receipt["states"] if state["action"] == "requires_stage2"]:
                lines.append(f"  stage 2       {row['slug']}: {row.get('reason', '')}")
            if receipt["link_conflicts"]:
                lines.append(
                    "links stored with a different predicate (--apply refuses): "
                    + "; ".join(receipt["link_conflicts"][:5])
                )
            if receipt["supersessions"]:
                lines.append(
                    "supersessions the bundle records (carried, no link written): "
                    + ", ".join(
                        f"{new} <- {', '.join(olds)}"
                        for new, olds in list(receipt["supersessions"].items())[:10]
                    )
                )
            if receipt["retire_unnamed"]:
                lines.append(
                    "pages the bundle dropped with no recorded reason (left alone): "
                    + ", ".join(receipt["retire_unnamed"][:10])
                )
            if receipt["claims_not_in_bundle"]:
                lines.append(
                    "claims the bundle no longer carries (kept): "
                    f"{receipt['claims_not_in_bundle']}"
                )
            lines.append(receipt["next_step"])
            lines.append(f"diff_hash={receipt['diff_hash']}")
            lines.append(
                "Re-run with --apply --diff-hash <the line above> to write them."
            )
        else:
            lines.append(
                "pages_proposed={pages_proposed} drafts_updated={drafts_updated} "
                "drafts_withdrawn={drafts_withdrawn} claims_proposed={claims_proposed} "
                "links_created={links_created}".format(**receipt)
            )
            lines.append(receipt["next_step"])
        self.stdout.write("\n".join(lines))

    @staticmethod
    def _row_line(row: dict) -> str:
        if row["action"] == brain_bundle_delta.ACTION_LINK:
            detail = f"-> {row.get('target', '')} [{row.get('anchor', '')}]"
        else:
            detail = row.get("page_type_to") or ",".join(row.get("fields") or ())
            if row.get("claims_in"):
                detail = f"{detail} +{row['claims_in']} claim(s)".strip()
        return f"{row['action']:<15} {row['slug']:<60} {row.get('status', '')} {detail}".rstrip()

    @staticmethod
    def _counts_line(counts: dict) -> str:
        shown = " ".join(f"{key}={value}" for key, value in sorted(counts.items()) if value)
        return shown or "none"
