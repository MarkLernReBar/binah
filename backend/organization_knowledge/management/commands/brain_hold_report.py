"""Report which Brain proposals a hold would keep for a person, and the policy behind it.

Mark's ruling of 2026-11-09 — "Hold risky pages; Accept all takes the rest" — puts five
hold modes in front of Accept all (``brain_hold``): a contradicted page, a punctuation
duplicate, a company/account/contact record, a claim whose source does not resolve, and a
page whose sender identity nobody confirmed. This command answers, for one organization,
"what would be held right now, and why" — before anyone presses Accept all.

It is read only. Nothing here accepts, dismisses, decides, retires or writes any row: the
report's own promise is that its two runs a minute apart see the same state unless
something else changed it. It also never runs a model: every verdict comes from the
organization's own rows.

The counts are over the rows EXAMINED. With ``--limit`` the examined window is bounded, so
each count is a floor and the report's header says so.

Usage::

    python manage.py brain_hold_report --org-id <uuid>
    python manage.py brain_hold_report --org-id <uuid> --json
    python manage.py brain_hold_report --org-id <uuid> --limit 500

Exit code is always 0: a report is not a gate. A policy this build cannot read is the one
thing that changes every verdict, and it is printed first, in full.
"""

from __future__ import annotations

import json
import uuid

from django.core.management.base import CommandError

from organization_knowledge import brain_hold, brain_review
from organization_knowledge.services import (
    READ_PERMISSION,
    KnowledgeRequestContext,
    KnowledgeServiceError,
)
from tenancy.context import clear_current_organization, set_current_organization_id
from tenancy.management.tenant_command import TenantScopedCommand

#: A person scans a list; a 5,000-page organization's report stays readable. The JSON
#: carries every examined row, and the human list says how many it did not print.
MAX_PRINTED_ROWS = 200


class Command(TenantScopedCommand):
    help = (
        "Report which outstanding Brain proposals a hold would keep for a person, with "
        "the mode, reason and evidence for each, and the organization's hold policy. "
        "Read only."
    )

    def add_tenant_arguments(self, parser) -> None:
        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            help=(
                "Examine at most this many outstanding rows of each kind (0, the default, "
                "examines everything). Every count is then over the examined window and "
                "the report says so."
            ),
        )
        parser.add_argument(
            "--org-slug",
            default=None,
            help=(
                "Cross-check only (and the selector on a single-database cell): the slug "
                "of the organization the tenant selector bound"
            ),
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
        if limit is None or limit < 0:
            raise CommandError("--limit must be a nonnegative whole number")
        context = KnowledgeRequestContext.from_system_principal(
            organization=organization,
            actor_id="system:brain-hold-report",
            permission_scope=(READ_PERMISSION,),
            purpose="report which Brain proposals a hold would keep for a person",
            request_id=f"brain-hold-report:{uuid.uuid4()}",
            system_actor_reason="an operator asked which proposals are held, from the command line",
        )
        set_current_organization_id(organization.id)
        try:
            report = brain_review.outstanding_holds(context, limit=limit)
        except KnowledgeServiceError as exc:
            raise CommandError(f"brain_hold_report: {exc}") from exc
        finally:
            clear_current_organization()
        report["organization_slug"] = organization.slug
        report["limit"] = limit
        self._emit(report, options["json"])

    # -- output ----------------------------------------------------------

    def _emit(self, report: dict, as_json: bool) -> None:
        if as_json:
            self.stdout.write(json.dumps(report, indent=2, sort_keys=True, default=str))
            return
        policy = report["policy"]
        outstanding = report["outstanding"]
        window = "examined window" if report["limited"] else "all outstanding proposals"
        lines = [
            "BRAIN HOLD REPORT (read only)",
            f"organization={report['organization_slug']} ({report['organization_id']})",
            f"outstanding: {outstanding['pages']} page(s), {outstanding['claims']} fact(s), "
            f"{outstanding['edits']} edit(s) — {outstanding['total']} in all",
            f"held: {report['held_total']} of the {window}",
        ]
        if policy["policy_invalid"]:
            lines.append("POLICY CANNOT BE READ — every outstanding proposal is held:")
            lines.append(f"  {policy['defect']}")
        elif not policy["present"]:
            lines.append(
                "policy: absent, so every mode is on (set brain_hold_policy on the "
                "organization to turn one off)"
            )
        else:
            lines.append(
                "policy: on = " + (", ".join(policy["modes"]) or "none (every hold is off)")
            )
        off = [mode for mode in brain_hold.HOLD_MODES if mode not in policy["modes"]]
        if not policy["policy_invalid"] and off:
            lines.append("policy: off = " + ", ".join(off))
        if report["counts"]:
            lines.append("held by mode:")
            for mode, count in sorted(report["counts"].items()):
                lines.append(f"  {mode}: {count}")
        else:
            lines.append("nothing is held")
        if report["rows"]:
            lines.append("held proposals:")
            for row in report["rows"][:MAX_PRINTED_ROWS]:
                lines.append(
                    f"  - {row['kind']} {row['page_slug'] or row['title']} "
                    f"[{row['mode']}] {row['reason']} — {row['evidence']}"
                )
            withheld = len(report["rows"]) - MAX_PRINTED_ROWS
            if withheld > 0:
                lines.append(f"  … and {withheld} more (use --json for every row)")
        if report["limited"]:
            lines.append(
                f"NOTE: --limit {report['limit']} examined a window, so every count above "
                "is a floor, not the organization's total."
            )
        self.stdout.write("\n".join(lines))
