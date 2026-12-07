"""Reclaim engine runs abandoned by crashed workers.

Report-first by design, matching the house style of
``provision_sequence_builder_policy``: it prints what it would reclaim and
changes nothing until ``--apply`` is passed. Safe to re-run -- claiming skips
locked rows and ``finish_engine_run`` no-ops on an already-terminal run.
"""

from __future__ import annotations

import json
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from command_center.engine_run_reaper import (
    DEFAULT_REAP_LIMIT,
    MAX_REAP_LIMIT,
    reap_stale_engine_runs,
)
from command_center.engine_run_lease import reap_after_seconds


class Command(BaseCommand):
    help = (
        "Terminalize RUNNING engine runs abandoned past the reap threshold so they "
        "stop throttling an organization's capacity. Report-only unless --apply."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--org-id",
            action="append",
            default=[],
            dest="org_ids",
            help="Organization id to reap (repeatable).",
        )
        parser.add_argument(
            "--org-slug",
            action="append",
            default=[],
            dest="org_slugs",
            help="Organization slug to reap (repeatable).",
        )
        parser.add_argument(
            "--all-orgs",
            action="store_true",
            help="Reap every active organization.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=DEFAULT_REAP_LIMIT,
            help=f"Max runs claimed per organization per pass (<= {MAX_REAP_LIMIT}).",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Actually terminalize. Without this the command only reports.",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            dest="as_json",
            help="Emit the report as JSON.",
        )

    def handle(self, *args, **options):
        organizations = self._resolve_organizations(options)
        if not organizations:
            raise CommandError(
                "No organizations selected. Pass --org-id, --org-slug, or --all-orgs."
            )

        report = reap_stale_engine_runs(
            organizations=organizations,
            limit=options["limit"],
            apply=options["apply"],
        )

        if options["as_json"]:
            self.stdout.write(json.dumps(report, indent=2, sort_keys=True))
            return

        mode = "APPLIED" if options["apply"] else "REPORT ONLY (pass --apply to reclaim)"
        self.stdout.write(f"Reap threshold: {reap_after_seconds()}s")
        self.stdout.write(f"Mode: {mode}")
        reclaimable = report["scanned"] - report["held_back_count"]
        self.stdout.write(
            f"Scanned {report['scanned']}, reclaimable {reclaimable}, "
            f"reaped {report['reaped']}, steps terminalized {report['steps_terminalized']}, "
            f"held back {report['held_back_count']}"
        )
        # A refused organization scanned nothing, so it must be reported BEFORE the
        # scanned-zero filter below. Otherwise a sweep that could not see any rows
        # would print an entirely clean summary.
        bind_failures = report.get("tenant_bind_failures", 0)
        if bind_failures:
            self.stderr.write(
                self.style.ERROR(
                    f"Tenant scope refused for {bind_failures} organization(s): "
                    "no runs were claimed or settled for them."
                )
            )
        for org_report in report["organizations"]:
            if not org_report.get("tenant_bound", True):
                self.stderr.write(
                    self.style.ERROR(
                        f"  org {org_report['organization_id']}: REFUSED "
                        f"({org_report.get('tenant_bind_error') or 'tenant scope unavailable'})"
                    )
                )
                continue
            if not org_report["scanned"]:
                continue
            self.stdout.write(
                f"  org {org_report['organization_id']}: "
                f"scanned {org_report['scanned']}, reaped {org_report['reaped']}, "
                f"held back {org_report['held_back_count']}"
            )
            for failed in org_report.get("settle_failed", []):
                self.stderr.write(
                    self.style.ERROR(
                        f"    settle failed {failed['engine_run_id']}: {failed['error']}"
                    )
                )
            for held in org_report["held_back"]:
                self.stdout.write(
                    f"    held back {held['engine_run_id']} ({held['reason']}): "
                    f"{len(held['outbox_rows'])} non-terminal outbox row(s)"
                )

    def _resolve_organizations(self, options):
        """Resolve organizations through the public command-center service.

        Deliberately not ``users.models.Organization``: the control plane must
        reach identity through a published capability, not by importing another
        surface's models.
        """

        from users.command_center_service import (
            find_command_center_organization_by_id,
            find_command_center_organization_by_slug,
            list_active_organization_refs,
            organization_ref_id,
        )

        resolved: dict[str, Any] = {}
        if options["all_orgs"]:
            for ref in list_active_organization_refs():
                organization = find_command_center_organization_by_id(
                    organization_ref_id(ref)
                )
                if organization is not None:
                    resolved[str(organization.pk)] = organization
        for organization_id in options["org_ids"]:
            organization = find_command_center_organization_by_id(organization_id)
            if organization is None:
                raise CommandError(f"Unknown organization id {organization_id!r}")
            resolved[str(organization.pk)] = organization
        for slug in options["org_slugs"]:
            organization = find_command_center_organization_by_slug(slug)
            if organization is None:
                raise CommandError(f"Unknown organization slug {slug!r}")
            resolved[str(organization.pk)] = organization
        return list(resolved.values())
