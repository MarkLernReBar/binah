"""Management command to inspect or apply Company Brain topology, core-pack, and gap enrichments."""

from __future__ import annotations

import json
import uuid

from django.core.management.base import BaseCommand, CommandError

from organization_knowledge.brain_corpus_enrichment import enrich_brain_corpus
from organization_knowledge.services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeRequestContext,
)
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.rls import tenant_database_unit_if_unbound


class Command(BaseCommand):
    help = "Audit or apply tenant-scoped Company Brain semantic links, Always-On Core marks, and catalog gap proposals."

    def add_arguments(self, parser):
        parser.add_argument("--org-id", required=True, help="Target Organization UUID")
        parser.add_argument(
            "--apply",
            action="store_true",
            default=False,
            help="Write accepted semantic links, core marks, and gap proposals (default: dry-run)",
        )

    def handle(self, *args, **options):
        try:
            org_uuid = uuid.UUID(str(options["org_id"]).strip())
        except ValueError as exc:
            raise CommandError("--org-id must be a valid UUID") from exc

        apply_writes = bool(options["apply"])
        scopes = (READ_PERMISSION, WRITE_PERMISSION) if apply_writes else (READ_PERMISSION,)

        alias = current_tenant_db_alias()
        with tenant_database_unit_if_unbound(str(org_uuid), using=alias):
            ctx = KnowledgeRequestContext.from_system_principal(
                organization=str(org_uuid),
                actor_id="system:enrich-brain-corpus",
                permission_scope=scopes,
                purpose="Audit or apply Company Brain graph and core-pack enrichment.",
                request_id=f"enrich-brain:{org_uuid}:{uuid.uuid4().hex[:10]}",
                system_actor_reason="Operator management command enrich_brain_corpus.",
            )
            result = enrich_brain_corpus(ctx, apply=apply_writes)

        self.stdout.write(json.dumps(result.to_mapping(), indent=2, sort_keys=True))
