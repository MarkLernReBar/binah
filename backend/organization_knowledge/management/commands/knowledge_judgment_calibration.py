"""Calibration report for the knowledge review triage labels (PRD Slice 3).

Answers "when triage said X, what did humans decide?" for decided candidates:
agreement per triage label, the accepted-versus-rejected support-score
distribution, and a read of the ``_route_support`` cut points (0.5 and 1.5) at
the cut and at plus or minus 0.1.

Read-only by construction: the command writes no row, records no receipt, and
never changes a cut point, a label, a candidate or an annotation. It reports;
tuning is a reviewed code change, not a command-line action.

Usage:
    manage.py knowledge_judgment_calibration                     # per-organization blocks
    manage.py knowledge_judgment_calibration --org <uuid>        # one organization
    manage.py knowledge_judgment_calibration --limit 100 --json  # bounded, machine-readable
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from organization_knowledge.judgment_calibration import (
    DEFAULT_LIMIT,
    CalibrationDataError,
    calibration_report,
    render_report_table,
)


class Command(BaseCommand):
    help = (
        "Compare triage labels with human decisions on decided candidates "
        "(read-only; it never tunes a cut point or changes a row)"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--org",
            "--organization",
            dest="org",
            default="",
            help="Organization id to report on (default: every organization, kept separate)",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=DEFAULT_LIMIT,
            help=(
                "Maximum decided candidates per organization, newest decisions "
                f"first (default {DEFAULT_LIMIT})"
            ),
        )
        parser.add_argument(
            "--json",
            action="store_true",
            dest="as_json",
            help="Print the machine-readable report instead of the plain table",
        )

    def handle(self, *args, **options):
        limit = int(options["limit"])
        if limit < 1:
            raise CommandError("--limit must be a positive integer")
        organization_id = str(options["org"] or "").strip()
        if organization_id:
            self._require_known_organization(organization_id)
        try:
            report = calibration_report(
                organization_id=organization_id or None,
                limit=limit,
            )
        except CalibrationDataError as exc:
            raise CommandError(str(exc)) from exc
        if options["as_json"]:
            self.stdout.write(json.dumps(report.to_dict(), indent=2, sort_keys=True))
        else:
            self.stdout.write(render_report_table(report))

    def _require_known_organization(self, organization_id: str) -> None:
        from uuid import UUID

        from users.models import Organization

        try:
            parsed = UUID(organization_id)
        except ValueError as exc:
            raise CommandError("--org must be a UUID") from exc
        if not Organization.objects.filter(id=parsed).exists():
            raise CommandError(f"unknown organization {organization_id}")
