"""Assess the served-citation criterion for an organization's accepted knowledge.

Unlike ``seed_alpha_local_knowledge_fixture``, which is deliberately local-only
(it refuses unless ``DEBUG`` is true and ``--confirm-local`` is passed), this
command is a read: it works on any build, including a served one. That split is
the point. A deployed environment can run this check and produce a receipt
today; it cannot seed a labelled corpus until a governed ingestion path exists.

Two corpora, one check. With ``--fixture-run-id`` the criterion is judged against
the labelled fixture corpus the seed command wrote. Without it the criterion is
judged against whatever accepted knowledge the organization holds, so content
ingested through a real intake door — and not only the fixture — can satisfy it.
The receipt says which corpus it used, what it proves and what it does not, and
the check never reports a pass it cannot support.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from django.core.management.base import BaseCommand, CommandError

from command_center.platform_service_gateway import PlatformServiceInvocationContext
from organization_knowledge.fixture_corpus import FIXTURE_CLAIM_TEXT
from organization_knowledge.platform_service_handlers import register_platform_service_handlers
from organization_knowledge.served_citation_acceptance import (
    SERVED_RESOLVE_CONSUMER,
    assess_served_citation,
)
from tenancy.context import clear_current_organization, set_current_organization_id
from users.models import Organization

#: The labelled corpus's own claim wording, used when no ``--query`` is given in
#: fixture mode, so the writer and the reader cannot drift.
_DEFAULT_FIXTURE_QUERY = FIXTURE_CLAIM_TEXT


class Command(BaseCommand):
    help = (
        "Read the served knowledge interface and report whether an accepted "
        "corpus is served as a claim carrying the citation of the record it "
        "came from."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument("--org-slug", required=True)
        parser.add_argument(
            "--fixture-run-id",
            default="",
            help=(
                "Judge the labelled fixture corpus for this run id. Omit to judge "
                "the organization's accepted knowledge, whichever intake door wrote it."
            ),
        )
        parser.add_argument(
            "--query",
            default="",
            help=(
                "The question to ask the served read. Required without "
                "--fixture-run-id; defaults to the fixture corpus's claim wording with it."
            ),
        )
        parser.add_argument(
            "--object-type",
            action="append",
            dest="object_types",
            default=[],
            help="Narrow the accepted corpus to this object type. Repeatable.",
        )
        parser.add_argument("--limit", type=int, default=20)
        parser.add_argument(
            "--require-served-citation",
            action="store_true",
            help="Exit non-zero unless the served read returns the cited corpus claim.",
        )

    def handle(self, *args, **options):
        organization = Organization.objects.filter(
            slug=options["org_slug"],
            is_active=True,
        ).first()
        if organization is None:
            raise CommandError(f"active organization {options['org_slug']!r} does not exist")
        if not 1 <= int(options["limit"]) <= 100:
            raise CommandError("--limit must be between 1 and 100")
        fixture_run_id = str(options["fixture_run_id"] or "")
        query = str(options["query"] or "").strip() or (
            _DEFAULT_FIXTURE_QUERY if fixture_run_id else ""
        )
        if not query:
            raise CommandError(
                "--query is required when the corpus is the organization's accepted "
                "knowledge: the criterion is about the question the read answered"
            )

        register_platform_service_handlers()
        set_current_organization_id(organization.id)
        try:
            receipt = assess_served_citation(
                self._acceptance_context(organization),
                query=query,
                fixture_run_id=fixture_run_id,
                object_types=tuple(options["object_types"]),
                limit=options["limit"],
            )
        finally:
            clear_current_organization()

        self.stdout.write(json.dumps(receipt, sort_keys=True))
        if options["require_served_citation"] and receipt["status"] != "pass":
            raise CommandError(
                "served citation acceptance failed: "
                f"{receipt['reason']} (corpus {receipt['corpus_kind']}, "
                f"{receipt['query']!r})"
            )

    @staticmethod
    def _acceptance_context(
        organization: Organization,
    ) -> PlatformServiceInvocationContext:
        return PlatformServiceInvocationContext.from_authenticated_runtime(
            organization=organization,
            actor=SimpleNamespace(id="system:brain-served-citation-acceptance"),
            consumer_surface=SERVED_RESOLVE_CONSUMER,
            purpose="brain_served_citation_acceptance",
            # ``assess_served_citation`` mints the read identity per assessment,
            # so repeated runs never replay an earlier receipt.
            request_id="brain-served-citation-acceptance",
            permission_scope=("authenticated", "knowledge:read"),
        )
