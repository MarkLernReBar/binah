"""Admit one OKF drop (directory or zip) into a tenant, as the named org admin.

    manage.py ingest_okf_drop --org-slug <slug> --admin-user-id <id> --kind brain_pages <path>

The operator twin of ``POST /api/v1/organization-knowledge/okf-drops/``: the same
lane, bounds, typed refusals and atomicity, and the same bar for who may upload
(an organization admin). ``--dry-run`` parses and validates the whole drop and
resolves its references, then rolls the transaction back.
"""

from __future__ import annotations

import json
import logging
import uuid
from types import SimpleNamespace

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from organization_knowledge.okf import OkfProfileError, ingest_okf_drop
from organization_knowledge.okf.brain_ingest import ingest_brain_drop
from organization_knowledge.services import (
    WRITE_PERMISSION,
    KnowledgeRequestContext,
    KnowledgeServiceError,
)
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import clear_current_organization, set_current_organization_id
from users.models import Organization, UserProfile
from users.permissions import IsOrganizationAdmin

logger = logging.getLogger(__name__)


class _DryRunRollback(Exception):
    """Sentinel raised to roll a validated dry run back."""



class Command(BaseCommand):
    help = "Admit an OKF drop as candidate proposals or Company Brain pages (org admin only)."

    def add_arguments(self, parser):
        parser.add_argument("path", help="OKF drop: a directory or a .zip")
        parser.add_argument("--org-slug", required=True)
        parser.add_argument("--admin-user-id", required=True, help="Id of an organization admin of that org")
        parser.add_argument("--kind", choices=("candidates", "brain_pages"), default="brain_pages")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        organization = Organization.objects.filter(slug=options["org_slug"]).first()
        if organization is None:
            raise CommandError(f"no organization with slug {options['org_slug']!r}")
        profile = (
            UserProfile.objects.filter(user_id=options["admin_user_id"], organization=organization)
            .select_related("user")
            .first()
        )
        if profile is None or not IsOrganizationAdmin().has_permission(
            SimpleNamespace(user=profile.user), None
        ):
            raise CommandError("the named user is not an administrator of that organization")
        context = KnowledgeRequestContext._build(
            organization=organization,
            actor_id=profile.user_id,
            permission_scope=(WRITE_PERMISSION,),
            purpose="Operator OKF drop admission.",
            request_id=f"okf-drop-cli:{uuid.uuid4()}",
        )
        ingest = ingest_brain_drop if options["kind"] == "brain_pages" else ingest_okf_drop
        set_current_organization_id(str(organization.id))
        try:
            if options["dry_run"]:
                try:
                    with transaction.atomic(using=current_tenant_db_alias()):
                        result = ingest(context, options["path"])
                        raise _DryRunRollback
                except _DryRunRollback as rollback:
                    # Deliberate control flow: the dry run's transaction is
                    # rolled back above and its parsed result is reported below.
                    logger.debug("okf drop dry run rolled back: %r", rollback)
            else:
                result = ingest(context, options["path"])
        except OkfProfileError as exc:
            raise CommandError(f"{exc.code}: {exc}") from exc
        except KnowledgeServiceError as exc:
            raise CommandError(str(exc)) from exc
        finally:
            clear_current_organization()
        self.stdout.write(json.dumps(result, indent=2, sort_keys=True, default=str))
