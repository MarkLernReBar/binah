"""Execution-time active/suspended tenant gate for task-outbox execution.

D25 A10 (B2/S3, ``docs/architecture/components/celery-workers.md``): claim-time
``CallContext`` reconstitution checks identity/tenant-scope validity but never
active/suspended status, and the admission-side roster cache used by
dispatch/publish is explicitly efficiency-only, not the enforcement point --
a suspended tenant sitting in a still-fresh cache is expected to be caught
here, at execution time, not there. This module closes that gap: callers
invoke :func:`require_active_organization` immediately after a row is claimed
and before authority validation or ``run()`` so a since-suspended tenant's
already-admitted row is never executed.
"""

from __future__ import annotations

from uuid import UUID

from django.core.exceptions import ObjectDoesNotExist

from task_outbox.organization_read import get_organization as get_command_center_organization_by_id


class OrganizationSuspendedError(RuntimeError):
    """Raised when a claimed row's organization is not active right now.

    Covers both an explicitly deactivated/suspended organization and one that
    no longer exists at all -- both must fail closed identically, never run.
    THAT IS UNCHANGED. What changed is the DIAGNOSIS, not the posture.

    ``users`` left the router's pinned partition, so this read follows the
    delivery's tenant bind instead of always landing on the shared database.
    "Does not exist" therefore acquired a THIRD meaning: not suspended, not
    deleted, but *this tenant's database does not carry the row yet* -- a
    provisioning gap. Reporting that as "organization X is not active" sends an
    operator to look at tenant status, which is the wrong place entirely.

    So the two causes are still handled identically and still fail closed; they
    are merely no longer described identically. :attr:`reason` carries the
    discriminator and the message names the alias, so a worker log says where to
    look.
    """

    def __init__(self, organization_id: UUID | str, *, reason: str = "inactive", alias: str = ""):
        self.organization_id = organization_id
        self.reason = reason
        self.alias = alias
        if reason == "not_found":
            where = f" on alias {alias!r}" if alias else ""
            message = (
                f"organization {organization_id} not found{where} -- "
                "check tenant provisioning, not tenant status"
            )
        else:
            message = f"organization {organization_id} is not active"
        super().__init__(message)


def require_active_organization(organization_id: UUID | str) -> None:
    """Fail closed unless ``organization_id`` is active right now.

    Reads through the same ``users.command_center_service`` boundary Command
    Center already uses for organization lookups -- a local ORM read, not a
    control-plane HTTP call -- so it is safe to call on every migrated task's
    execution path.

    THE READ IS UNQUALIFIED ON PURPOSE, and that is a change from what this
    docstring used to say. It described "the shared organization registry",
    which was true while ``users`` was pinned. It is not any more: the read
    follows the delivery's tenant bind, so for a dedicated tenant it resolves on
    that tenant's own alias, where the authoritative row lives. Adding
    ``using=DEFAULT_DB_ALIAS`` would reinstate exactly the cross-partition read
    the isolation work removed, and would consult the shared row, which is the
    wrong answer once the tenant owns its own.

    Raises :class:`OrganizationSuspendedError` for a suspended organization and
    for one that is absent from the bound database, distinguishing the two in the
    message only; returns ``None`` silently otherwise.
    """

    from tenancy.connection_manager import current_tenant_db_alias

    try:
        organization = get_command_center_organization_by_id(str(organization_id))
    except ObjectDoesNotExist as exc:
        # Absent from the bound database. Under a dedicated bind the likeliest
        # cause is a provisioning gap, not a suspension, so name the alias.
        try:
            alias = current_tenant_db_alias()
        except Exception:  # pragma: no cover - never mask the original failure
            alias = ""
        raise OrganizationSuspendedError(
            organization_id, reason="not_found", alias=alias
        ) from exc
    if not bool(getattr(organization, "is_active", False)):
        raise OrganizationSuspendedError(organization_id, reason="inactive")
