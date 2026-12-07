"""List unmapped object types and let Jev propose a core kind for confirmation.

Read-only by default: it reports every ``object_type`` the organization actually
wrote that resolves through nothing, and one Jev judgment per label proposing the
closest declared core kind. ``--confirm label=kind`` is the only write, and it
writes a **tenant label** (Level 2). It can never add a core kind.

The judgment rows are persisted on the label with status ``proposed`` so a human
can review the question, chosen value, mass, latency and cost before confirming.
An unconfirmed proposal does not classify anything.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import clear_current_organization, set_current_organization_id
from users.models import Organization

from organization_knowledge.judgment_object_type import (
    MAX_PROPOSALS,
    OBJECT_TYPE_PROPOSAL_JOB,
    outcome_metadata,
    propose_object_type_kinds,
)
from organization_knowledge.models import (
    AcceptedKnowledgeProjection,
    KnowledgeIdentityProjection,
    KnowledgeObject,
    KnowledgeObjectTypeLabel,
)
from organization_knowledge.object_types import (
    CORE_KINDS,
    LABEL_CONFIRMED,
    LABEL_PROPOSED,
    classify_object_type,
    load_organization_labels,
)


def _written_object_types(organization_id) -> list[tuple[str, int]]:
    """Every distinct label this organization has actually written, with its count."""

    using = current_tenant_db_alias()
    counts: dict[str, int] = {}
    for model in (KnowledgeObject, AcceptedKnowledgeProjection, KnowledgeIdentityProjection):
        for value, count in (
            model.objects.using(using)
            .filter(organization_id=organization_id)
            .values("object_type")
            .order_by()
            .annotate(count=Count("id"))
            .values_list("object_type", "count")
        ):
            key = str(value or "").strip()
            counts[key] = counts.get(key, 0) + int(count)
    return sorted(counts.items())


class Command(BaseCommand):
    help = (
        "Report object_type values that map to no declared kind, propose a core kind with"
        " Jev for human confirmation, and confirm a tenant label."
    )

    def add_arguments(self, parser):
        parser.add_argument("--org", required=True, help="Organization slug")
        parser.add_argument(
            "--confirm",
            action="append",
            default=[],
            metavar="LABEL=KIND",
            help="Confirm one tenant label, for example portfolio_company=account",
        )
        parser.add_argument(
            "--no-judge",
            action="store_true",
            help="Report unmapped labels without asking Jev",
        )

    def handle(self, *args, **options):
        organization = Organization.objects.filter(slug=options["org"]).first()
        if organization is None:
            raise CommandError(f"no organization with slug {options['org']!r}")
        set_current_organization_id(organization.id)
        try:
            with transaction.atomic(using=current_tenant_db_alias()):
                if options["confirm"]:
                    for assignment in options["confirm"]:
                        self._confirm(organization, assignment)
                    return
                self._report(organization, judge=not options["no_judge"])
        finally:
            clear_current_organization()

    def _confirm(self, organization, assignment: str) -> None:
        label, separator, kind = str(assignment).partition("=")
        label, kind = label.strip().lower(), kind.strip()
        if not separator or not label or not kind:
            raise CommandError(f"--confirm expects label=kind, got {assignment!r}")
        if kind not in CORE_KINDS:
            raise CommandError(
                f"{kind!r} is not a declared core kind; the closed set is:"
                f" {', '.join(CORE_KINDS)}"
            )
        row, created = KnowledgeObjectTypeLabel.objects.using(
            current_tenant_db_alias()
        ).get_or_create(
            organization=organization,
            label_key=label,
            defaults={
                "display_label": label.replace("_", " ").title(),
                "core_kind": kind,
                "status": LABEL_CONFIRMED,
            },
        )
        if not created:
            row.core_kind = kind
            row.status = LABEL_CONFIRMED
            row.save(update_fields=["core_kind", "status", "updated_at"])
        self.stdout.write(
            self.style.SUCCESS(f"confirmed {label!r} -> {kind} ({'created' if created else 'updated'})")
        )

    def _report(self, organization, *, judge: bool) -> None:
        labels = load_organization_labels(organization.id)
        unmapped: list[tuple[str, int]] = []
        self.stdout.write(f"Organization: {organization.slug}")
        self.stdout.write(f"{'object_type':40} {'rows':>6}  classification")
        for value, count in _written_object_types(organization.id):
            classification = classify_object_type(value, labels)
            result = (
                "UNMAPPED"
                if classification.unmapped
                else f"{classification.kind} ({classification.cause})"
            )
            self.stdout.write(f"{value or '(blank)':40} {count:>6}  {result}")
            if classification.unmapped:
                unmapped.append((value, count))

        if not unmapped:
            self.stdout.write(self.style.SUCCESS("every written object_type resolves"))
            return
        if not judge:
            self.stdout.write(self.style.WARNING("unmapped labels were not judged (--no-judge)"))
            return

        outcome = propose_object_type_kinds(
            organization_id=str(organization.id),
            object_types=[value for value, _count in unmapped][:MAX_PROPOSALS],
        )
        if outcome.proposals:
            self.stdout.write("")
            self.stdout.write(f"{'object_type':32} {'proposed':12} {'mass':>6}  status")
            for proposal in outcome.proposals:
                self.stdout.write(
                    f"{proposal.object_type:32} {proposal.proposed_kind or '-':12}"
                    f" {proposal.mass:>6.3f}  {proposal.status}"
                )
                self._store_proposal(organization, proposal, outcome)
            self.stdout.write("")
            self.stdout.write(
                "Confirm with --confirm <object_type>=<kind>. Jev never mints a core kind."
            )
        else:
            self.stdout.write(
                self.style.WARNING(
                    f"Jev made no proposal ({outcome.skip_reason}); no fallback was invented"
                )
            )

    def _store_proposal(self, organization, proposal, outcome) -> None:
        using = current_tenant_db_alias()
        row, created = KnowledgeObjectTypeLabel.objects.using(using).get_or_create(
            organization=organization,
            label_key=proposal.object_type,
            defaults={
                "display_label": proposal.object_type.replace("_", " ").title(),
                "core_kind": proposal.proposed_kind,
                "status": LABEL_PROPOSED,
                "proposal": {
                    "job": OBJECT_TYPE_PROPOSAL_JOB,
                    **outcome_metadata(outcome),
                    "judged": proposal.as_row(),
                },
            },
        )
        if created:
            return
        row.core_kind = proposal.proposed_kind
        row.status = LABEL_PROPOSED
        row.proposal = {
            "job": OBJECT_TYPE_PROPOSAL_JOB,
            **outcome_metadata(outcome),
            "judged": proposal.as_row(),
        }
        row.save(update_fields=["core_kind", "status", "proposal", "updated_at"])
