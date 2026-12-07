"""Run one dreaming night for one organization, on demand, through the scheduled path.

The scheduled dreaming family dispatches ``run_consolidation_for_organization`` with
``job="dreaming"`` once a night. This command calls that same leaf with the kwargs the family
builds, so an on-demand night and a scheduled night share one code path, one tenant guard and
one receipt. Nothing here re-implements dreaming.

A dry run is the default and writes nothing: the night runs inside one transaction, the report
is read inside it, and the transaction is rolled back. ``--apply`` commits. A night that is
already recorded replays its receipt, so the same organization and night can be re-run safely.

The tenant is named with ``--org-id`` or ``--tenant``, never by slug alone. Under routing a slug
cannot pick the tenant database, and the base command refuses it. ``--org-slug`` only checks that
the bound organization is the one the operator meant.
"""

from __future__ import annotations

import datetime as dt

from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone

from organization_knowledge.consolidation import (
    DREAMING_JOB,
    consolidation_enabled,
    run_consolidation_for_organization,
)
from organization_knowledge.dreaming import DREAMING_OPERATION, dreaming_context, nightly_report
from organization_knowledge.models import KnowledgeAccessReceipt
from organization_knowledge.services import _bind_database_scope
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import clear_current_organization, set_current_organization_id
from tenancy.management.tenant_command import TenantScopedCommand


class DreamingNightRefused(CommandError):
    """This organization cannot run a dreaming night. The message says how to enable one."""


def _refusal(organization) -> str:
    return (
        f"organization {organization.slug} has no knowledge_consolidation_enabled flag, so it "
        "runs no dreaming night. To enable it, set Organization.settings"
        "['knowledge_consolidation_enabled'] to True for this organization, then re-run."
    )


def _night(value: str | None) -> dt.date:
    if value is None:
        return timezone.now().astimezone(dt.timezone.utc).date()
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise CommandError(f"--night must be a UTC date as YYYY-MM-DD, got {value!r}")


def _render(organization, night, *, apply, result, report, replayed) -> str:
    mode = "APPLIED" if apply else "DRY RUN (nothing written)"
    lines = [f"{mode}: organization {organization.slug} ({organization.id}), night {night}"]
    if replayed:
        lines.append(
            "this night was already recorded; its stored receipt is replayed, "
            "and nothing new is written"
        )
    lines.append(
        f"status {result['status']}, weeks read {result['read_count']}, "
        f"signals read {result.get('signal_read_count', 0)}"
    )
    for item in report["observations"]:
        lines.append(f"observation {item['status']}: {item['statement']}")
        detail = f"  action {item['action']}, sources {len(item['source_read_ids'])}"
        if item["suppression_reasons"]:
            detail += ", suppressed: " + "; ".join(item["suppression_reasons"])
        lines.append(detail)
    for proposal in report["proposals"]:
        lines.append(f"proposal {proposal['slug']} [{proposal['status']}] {proposal['title']}")
        for claim in proposal["claims"]:
            lines.append(f"  - {claim['text']}")
    tending = result.get("tending")
    if tending:
        before, after, found = tending["before"], tending["after"], tending["found"]
        lines.append(
            f"brain before: {before['pages']} pages, {before['links']} links, "
            f"{before['orphan_pages']} pages nobody links to"
        )
        lines.append(
            f"brain after the night: {after['pages']} pages, {after['links']} links, "
            f"{after['orphan_pages']} pages nobody links to "
            f"(links written from already-accepted text: {tending['links_written']})"
        )
        lines.append(
            f"found: {found['unlinked_pages']} unlinked pages, {found['conflicts']} conflicting, "
            f"{found['stale']} possibly out of date; "
            f"phrasing {tending['phrasing'].get('status')}"
            + (f" ({tending['phrasing']['reason']})" if tending["phrasing"].get("reason") else "")
            + f"; model turns {tending['model_turns']}"
        )
        for change in tending["changes"]:
            lines.append(f"change {change['kind']} [{change['action']}] {change['page_slug']}: {change['note']}")
        lines.append(f"proposed edits waiting for a person: {tending['proposed_edits']}")
    lines.append(
        f"counts: proposals created {result['proposals_created']}, claims added "
        f"{result['claims_added']}, suppressed {result['suppressed_count']}"
    )
    if apply:
        lines.append(f"receipt {result['receipt']['receipt_id']}")
    else:
        lines.append("receipt: none (dry run rolled back)")
    return "\n".join(lines)


class Command(TenantScopedCommand):
    help = (
        "Run one dreaming night for one organization through the scheduled dreaming path. "
        "Dry run unless --apply. Name the tenant with --org-id or --tenant."
    )

    def add_tenant_arguments(self, parser):
        parser.add_argument(
            "--org-slug",
            default=None,
            help="Cross-check: must equal the slug of the organization the tenant selector bound.",
        )
        parser.add_argument(
            "--night",
            default=None,
            help="UTC night as YYYY-MM-DD. Defaults to today (UTC).",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Commit the night. Without this flag the command is a dry run.",
        )

    def handle_tenant(self, *args, tenant_db_alias=None, **options):
        organization = self.resolve_organization(options)
        slug = (options.get("org_slug") or "").strip()
        if slug and slug != organization.slug:
            raise CommandError(
                f"--org-slug {slug!r} does not match the organization the tenant selector "
                f"bound ({organization.slug!r}). Nothing ran."
            )
        night = _night(options.get("night"))
        apply = bool(options["apply"])
        context = dreaming_context(organization_id=organization.id, night=night)
        if not consolidation_enabled(context):
            raise DreamingNightRefused(_refusal(organization))

        alias = current_tenant_db_alias()
        # The receipt-existence read is an org-scoped read under FORCED RLS: a
        # non-BYPASSRLS role reads ZERO ROWS from it unless app.org_id is live
        # on the connection, so an unbound lookup reports "not recorded" for a
        # night that WAS recorded. set_current_organization_id below binds the
        # ambient ContextVar only -- the GUC comes from _bind_database_scope,
        # the same first-statement-in-the-atomic discipline nightly_report
        # uses for this same replay read. The explicit organization predicate
        # stays: it is what scopes the read for a role that still carries
        # BYPASSRLS, where the policy binds nothing.
        with transaction.atomic(using=alias):
            _bind_database_scope(context, using=alias)
            already_recorded = KnowledgeAccessReceipt.all_objects.filter(
                organization=organization,
                request_id=context.request_id,
                operation=DREAMING_OPERATION,
            ).exists()
        set_current_organization_id(organization.id)
        try:
            with transaction.atomic(using=alias):
                result = run_consolidation_for_organization.run(
                    organization_id=str(organization.id),
                    as_of=f"{night.isoformat()}T00:00:00+00:00",
                    job=DREAMING_JOB,
                )
                report = nightly_report(context, night=night)
                if not apply:
                    transaction.set_rollback(True)
        finally:
            clear_current_organization()

        self.stdout.write(
            _render(
                organization,
                night,
                apply=apply,
                result=result,
                report=report,
                replayed=already_recorded,
            )
        )
