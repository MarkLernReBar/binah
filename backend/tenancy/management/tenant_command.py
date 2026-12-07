"""``TenantScopedCommand``: a management command that names its tenant, or refuses.

THE DEFECT THIS CLOSES
----------------------

A management command has no ambient tenant context. There is no Host header to
resolve and no message header to read, so nothing sets ``app.org_id`` and nothing
sets the organization contextvar. Every tenant-scoped table then reads with no
organization on the connection, and the consequence depends entirely on the
policy posture -- which is not a thing a command should be able to get wrong
silently:

* under this build's advisory policy an unbound read returns EVERY tenant's rows,
  so a "backfill one organization" sweep would touch all of them;
* under a fail-closed policy the same read returns ZERO rows, so the command
  reports "nothing to do" for an organization full of work.

Both outcomes are wrong and neither is loud. So the tenant is named explicitly,
and the ambient organization is bound for the whole ``handle_tenant`` call.

WHY ``--org-id`` IS DEFINED HERE AND ``--org-slug`` IS NOT
---------------------------------------------------------

The commands that subclass this already define ``--org-slug`` themselves, each
with a note that it is a CROSS-CHECK against the tenant the selector bound rather
than a selector. Defining it in the base as well would be a duplicate argparse
option string, which Django reports as a configuration error at command
construction. So the base owns ``--org-id``, subclasses own ``--org-slug``, and
:meth:`resolve_organization` reads whichever the caller supplied.

A SLUG IS A SAFE SELECTOR IN THIS BUILD, AND THAT IS A PROPERTY OF THE BUILD
--------------------------------------------------------------------------

In the source tree a slug cannot select a tenant, because ``users_organization``
is routed: resolving the slug needs the very database the resolution is needed
to choose. Binah has one database, so ``users_organization`` is always readable
and a slug resolves without a roster. The reason to prefer ``--org-id`` is that
it names the organization unambiguously even after a rename; the reason it is not
*required* is that there is no misplacement for a slug to cause here.

WHAT IS BOUND, AND WHAT IS NOT
------------------------------

The AMBIENT ORGANIZATION is bound for the block: the contextvar every scoped
manager and every knowledge entry reads. The ``app.org_id`` GUC is NOT bound
here, because it is transaction-local -- ``set_config(..., true)`` resets when
the transaction ends -- and this base class does not own the subclass's
transaction. Each command opens its own ``atomic`` and calls
``tenancy.rls.bind_organization_session`` inside it, which is the one place a
GUC write can be correct. A binder here would write a GUC that evaporates before
the first statement, which is the failure the source shipped once already.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator, Optional

from django.core.management.base import BaseCommand, CommandError

from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import organization_scope

__all__ = ["TenantScopedCommand"]


class TenantScopedCommand(BaseCommand):
    """Base for a command that reads or writes one organization's data.

    A subclass implements :meth:`handle_tenant` instead of ``handle`` and adds
    its own options in :meth:`add_tenant_arguments`. By the time
    :meth:`handle_tenant` runs, the ambient organization is bound or the command
    has already refused.
    """

    #: Set False on a subclass whose work is legitimately organization-wide (a
    #: fleet sweep, a cell-global lease). It then runs with no organization bound
    #: and MUST NOT touch organization-scoped data. An explicit opt-out rather
    #: than an opt-in, so the safe answer is the default one.
    requires_tenant = True

    def add_arguments(self, parser):
        parser.add_argument(
            "--org-id",
            dest="tenant_org_id",
            default=None,
            help=(
                "Organization UUID. The organization is bound for the whole "
                "command, so every organization-scoped read is scoped to it."
            ),
        )
        self.add_tenant_arguments(parser)

    def add_tenant_arguments(self, parser):
        """Subclass hook for options other than the organization selector."""

    def handle(self, *args, **options):
        with self.tenant_binding(options) as alias:
            return self.handle_tenant(*args, tenant_db_alias=alias, **options)

    def handle_tenant(self, *args, tenant_db_alias: Optional[str] = None, **options):
        raise NotImplementedError(
            "a TenantScopedCommand subclass must implement handle_tenant()"
        )

    # -- binding ---------------------------------------------------------
    @contextmanager
    def tenant_binding(self, options: dict[str, Any]) -> Iterator[Optional[str]]:
        """Bind the organization named by the options, or refuse.

        Refusals are ``CommandError`` -- an operator-facing message and a
        non-zero exit -- and never a traceback, because the operator's next action
        is to re-run with a different flag rather than to read a stack.
        """

        org_id = str(options.get("tenant_org_id") or "").strip()
        slug = str(options.get("org_slug") or "").strip()

        if org_id and slug:
            raise CommandError(
                "pass --org-id or --org-slug, not both: they are two spellings of "
                "the same question and a disagreement between them has no safe "
                "resolution"
            )

        if not org_id and not slug:
            if self.requires_tenant:
                raise CommandError(
                    "this command reads or writes one organization's data and no "
                    "organization was named, so it would run unscoped. Re-run with "
                    "--org-id <uuid> or --org-slug <slug>."
                )
            yield None
            return

        organization = self.resolve_organization(options)
        with organization_scope(organization):
            yield current_tenant_db_alias()

    # -- shared organization lookup --------------------------------------
    def resolve_organization(self, options: dict[str, Any]):
        """The ``Organization`` this run targets.

        ``users_organization`` carries no tenant row policy in this build, so this
        read needs no bind and cannot be emptied by one. It runs BEFORE the
        ambient organization is bound, which is the point: the command has to know
        which organization to bind.
        """

        from users.models import Organization

        org_id = str(options.get("tenant_org_id") or "").strip()
        slug = str(options.get("org_slug") or "").strip()
        if org_id:
            organization = Organization.objects.filter(id=org_id).first()
            selector = f"id={org_id}"
        elif slug:
            organization = Organization.objects.filter(slug=slug).first()
            selector = f"slug={slug}"
        else:
            raise CommandError(
                "name the organization with --org-id <uuid> or --org-slug <slug>"
            )
        if organization is None:
            raise CommandError(f"no organization found ({selector})")
        return organization
