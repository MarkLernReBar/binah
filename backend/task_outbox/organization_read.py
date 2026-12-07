"""Bound reads of the tenant row itself, for worker paths.

WHY THIS EXISTS RATHER THAN A BARE ``Organization.objects.get``
---------------------------------------------------------------

The organization row lives under the same row-level policy as every other tenant
table: with no ``app.org_id`` on the connection the policy lets the read through
(today's advisory posture) -- but the moment the policy is fail-closed, an
unbound read returns ZERO ROWS, and every caller here treats "no row" as a
decision. ``task_outbox.tenant_guard`` reads it to decide whether a delivery may
run, and ``task_outbox.publisher`` reads it to decide whether a schedule row may
be admitted. A read that silently emptied would turn a missing bind into
"organization suspended" and "organization does not exist" -- two refusals with
the wrong diagnosis, and one of them cancels the work.

So the read is bound, through the same binder the authorization layer uses
(``users.access_roles.organization_bound``): it opens its own atomic, binds the
organization it was asked about, and restores whatever the connection carried on
exit. One binder in the tree, so the GUC write, the transaction it needs and the
restore cannot drift between two copies.
"""

from __future__ import annotations

from users.access_roles import organization_bound
from users.models import Organization

__all__ = ["find_organization", "get_organization", "list_active_organization_refs"]


def get_organization(organization_id: object) -> Organization:
    """Return the organization or raise ``Organization.DoesNotExist``.

    Raises rather than answering ``None`` because the callers' next decision is a
    refusal that names the cause; an absent row and an unreadable one must not
    arrive as the same value.
    """

    identity = str(organization_id or "").strip()
    if not identity:
        raise Organization.DoesNotExist("an organization id is required to read the tenant row")
    with organization_bound(identity):
        return Organization.objects.get(id=identity)


def find_organization(organization_id: object) -> Organization | None:
    """Return the organization, or ``None`` when the id is blank or unknown."""

    identity = str(organization_id or "").strip()
    if not identity:
        return None
    with organization_bound(identity):
        return Organization.objects.filter(id=identity).first()


def list_active_organization_refs(
    *,
    slugs: tuple[str, ...] | list[str] | None = None,
) -> list[dict[str, str]]:
    """Every active organization of this cell, as the minimal reference dicts.

    CELL-WIDE AND DELIBERATELY UNBOUND. The beat drain, sweep, schedule fan-out
    and DLQ reconciler all start from "which tenants exist", a question that
    spans every organization and therefore cannot be asked under one tenant's
    ``app.org_id``. The row policy lets an unbound read through (its advisory
    posture), so the enumeration works; a caller that narrows with ``slugs``
    still reads unbound, because the answer it needs is the roster, not the
    tenant's own rows.

    The return shape is the one the source's ``users`` service published --
    ``id``, ``slug`` and ``name``, id first as a string -- because the callers
    index it positionally in log lines and parse ``ref["id"]`` into a UUID.
    """

    queryset = Organization.objects.filter(is_active=True)
    if slugs:
        queryset = queryset.filter(slug__in=list(slugs))
    return [
        {"id": str(organization.id), "slug": organization.slug, "name": organization.name}
        for organization in queryset.order_by("slug")
    ]
