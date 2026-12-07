"""Create the local identity, default Context Profile and first wiki snapshot together."""
from uuid import uuid4

from django.db import transaction
from django.utils import timezone

from context_profiles.provisioning import ensure_default_context_profile
from organization_knowledge.graph_snapshot import build_snapshot, latest_ready_snapshot
from organization_knowledge.services import READ_PERMISSION, WRITE_PERMISSION, KnowledgeRequestContext
from tenancy.context import organization_scope
from users.access_roles import organization_bound
from users.management.commands.bootstrap_workspace import Command as BootstrapIdentity
from users.models import Organization


class Command(BootstrapIdentity):
    def handle(self, *args, **options):
        with transaction.atomic():
            super().handle(*args, **options)
            organization = Organization.objects.get(slug=options["org_slug"].strip())
            with organization_scope(organization=organization), organization_bound(organization.pk):
                ensure_default_context_profile(organization=organization)
                context = KnowledgeRequestContext.from_system_principal(
                    organization=organization, actor_id="system:bootstrap-workspace",
                    permission_scope=(READ_PERMISSION, WRITE_PERMISSION),
                    purpose="Initialize the workspace wiki index.",
                    request_id=f"workspace-bootstrap:{uuid4()}",
                    system_actor_reason="Local workspace bootstrap command",
                )
                if latest_ready_snapshot(context) is None:
                    build_snapshot(context, as_of=timezone.now())
