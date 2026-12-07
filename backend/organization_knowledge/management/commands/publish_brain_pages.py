"""Publish accepted native Brain pages into the serving store, or retract stale ones.

Dry run by default. ``--apply`` writes. The command reconciles BOTH directions in
one pass:

* every ACCEPTED, native (``source_projection_id`` NULL) page whose ``page_type``
  is one of :data:`organization_knowledge.brain_publication.SERVING_PAGE_TYPES`
  is published, or reported as needing publication;
* every claim this publisher already published whose page is now absent, not
  accepted, not serving or not native is retracted.

Why a command exists beside the after-accept hook: the hook is off by default and
may fail (it never fails the acceptance), so "accepted but not yet published" is a
state an operator has to be able to see and clear. The scan IS the failure record
— the count is derived from the accepted pages, so a crashed or failed publish is
recovered by re-running, with no separate table to reconcile.

Usage::

    python manage.py publish_brain_pages --org-id <uuid>            # dry run
    python manage.py publish_brain_pages --org-id <uuid> --apply    # write
    python manage.py publish_brain_pages --org-id <uuid> --json
"""

from __future__ import annotations

import json
import time

from django.core.management.base import CommandError

from organization_knowledge import brain_publication
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import clear_current_organization, set_current_organization_id
from tenancy.management.tenant_command import TenantScopedCommand


class Command(TenantScopedCommand):
    help = (
        "Publish accepted native Brain pages of the served types into the accepted "
        "knowledge store Aria reads, and retract claims whose page stopped serving. "
        "Dry run by default."
    )

    def add_tenant_arguments(self, parser) -> None:
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write the publications and retractions. Without it, nothing is written",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Examine at most this many accepted pages (a bounded first run)",
        )
        parser.add_argument(
            "--org-slug",
            default=None,
            help="Cross-check only (and the selector on a single-database cell): the "
            "slug of the organization the tenant selector bound",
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
        limit = options.get("limit")
        if limit is not None and limit < 1:
            raise CommandError("--limit must be a positive whole number")
        set_current_organization_id(organization.id)
        started = time.monotonic()
        try:
            receipt = brain_publication.reconcile_organization(
                organization,
                apply=bool(options["apply"]),
                using=current_tenant_db_alias(),
                limit=limit,
            )
        finally:
            clear_current_organization()
        elapsed = time.monotonic() - started
        receipt["organization_slug"] = organization.slug
        receipt["elapsed_seconds"] = round(elapsed, 3)
        receipt["ms_per_page"] = (
            round(elapsed * 1000 / receipt["pages_examined"], 1)
            if receipt["pages_examined"]
            else 0.0
        )
        self._emit(receipt, options["json"])

    # -- output ----------------------------------------------------------

    def _emit(self, receipt: dict, as_json: bool) -> None:
        if as_json:
            self.stdout.write(json.dumps(receipt, sort_keys=True, default=str))
            return
        mode = "apply" if receipt["mode"] == "apply" else "dry run"
        verb = "published" if receipt["mode"] == "apply" else "would publish"
        retract_verb = "retracted" if receipt["mode"] == "apply" else "would retract"
        lines = [
            f"BRAIN PAGE PUBLICATION ({mode})",
            f"organization={receipt['organization_slug']} ({receipt['organization']})",
            (
                f"pages examined={receipt['pages_examined']} "
                f"{verb}={receipt['claims_published']} claim(s) on "
                f"{receipt['pages_published']} page(s), "
                f"unchanged={receipt['claims_unchanged']}, "
                f"{retract_verb}={receipt['claims_retracted']}"
            ),
            f"elapsed={receipt['elapsed_seconds']}s ({receipt['ms_per_page']} ms/page)",
        ]
        if receipt.get("retraction_sweep") == "skipped_limited":
            lines.append(
                "retraction sweep skipped: --limit examines a window, so a page outside "
                "it is not evidence that it stopped serving"
            )
        if receipt["published_identities"]:
            lines.append(f"{verb} claims:")
            lines.extend(f"  - {ref}" for ref in receipt["published_identities"][:50])
            if len(receipt["published_identities"]) > 50:
                lines.append(f"  … and {len(receipt['published_identities']) - 50} more")
        if receipt["retracted_identities"]:
            lines.append(f"{retract_verb} claims:")
            lines.extend(f"  - {ref}" for ref in receipt["retracted_identities"])
        pending = receipt["accepted_but_not_yet_published"]
        if pending:
            lines.append(f"accepted but not yet published: {len(pending)} page(s)")
            lines.extend(f"  - {slug}" for slug in pending[:50])
            if len(pending) > 50:
                lines.append(f"  … and {len(pending) - 50} more")
        if receipt["failures"]:
            lines.append(f"failures: {len(receipt['failures'])}")
            lines.extend(
                f"  - {key}: {reason}" for key, reason in sorted(receipt["failures"].items())
            )
        if receipt["mode"] != "apply":
            lines.append("Re-run with --apply to write these publications and retractions.")
        self.stdout.write("\n".join(lines))
