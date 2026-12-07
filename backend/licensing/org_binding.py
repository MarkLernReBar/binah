"""The ``core_platform`` copy of the ambient-context-safe ``app.org_id`` binder.

WHY THIS FILE EXISTS. The canonical implementation lives at
``backend/integrations/task_org_binding.py``. The campaign rule is "never import
across surfaces; copy the idiom", so ``licensing`` and ``tenancy_config`` (both
``core_platform``) carry their OWN copy under their own owner rather than
importing the private ``integrations`` module. THIS IS THE COPY the licensing
and tenant-contract hydration reads use.

THE IMPLEMENTATION BELOW IS VERBATIM from
``backend/integrations/task_org_binding.py`` and its module docstring records the
full reasoning, the placement rules and the measured residuals. Read that file
beside this one before changing a line here. What this file does NOT copy is
that docstring's ``integrations``-specific residual narrative; it lives at the
canonical site and is not republished here.

THE BINDER IS NAMED ``_bind_task_organization_guc`` ON PURPOSE. The flat token at
``dev_harness/migration_safety_checks.py`` credits that symbol BY NAME, so a
verbatim copy under this name needs NO ``dev_harness`` change and satisfies the
``task-tenant-bind`` gate. That gate credits EVERY module defining the name -- a
copy that keeps the name and weakens a leg inherits the credit silently, which
is why the body is a verbatim copy rather than a re-derivation.

WHY THIS LOCAL BINDER STAYS. Worker paths in this tree set the ambient
organization ContextVar WITHOUT writing a GUC (``tenancy/celery_context.py``,
the ``task_prerun`` receiver, and ``tenancy/celery_guards.py``'s unconditional
budgeting set), so a bare context variable is not proof that anything bound a
GUC on the connection. ``tenant_database_unit_if_unbound`` now reads this same
connection bind record, so it is no longer the counter-example it once was.
This copy remains until the consolidation row lands, for two reasons of its
own: a blank identity must YIELD, to preserve the cell-wide, organization-less
modes a few callers still support, and it never clears the caller's ambient
context. Bare ``tenant_database_unit`` is still wrong on that second count: it
CLEARS the ambient context on exit and writes an EMPTY ``app.org_id`` on a
nested exit, destroying a caller's live bind (``task_outbox/fanout.py``,
``integrations/outbox_handlers.py``).

WHY THE LICENSING READS USE IT. ``licensing.services`` reads and writes the
organization-scoped licensing tables, and ``tenancy_config.hydration`` reads
``TenantContractSet``. Under the non-owner ``cc_app`` role with row level
security on, an unset ``app.org_id`` blanks every one of those reads SILENTLY and
refuses every write. The binder keys its no-op leg on CONNECTION-LEVEL
BIND-RECORD LIVENESS plus an identity match (``organization_bind_is_live`` with
``ORG_BIND_RECORD_ATTR``), so a caller-owned live bind is a clean no-op while an
ambient-only context is upgraded to a real bind.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator
from uuid import UUID

from django.db import connections

from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import (
    get_current_organization,
    get_current_organization_id,
    organization_scope,
    set_current_organization,
    set_current_organization_id,
)
from tenancy.rls import ORG_BIND_RECORD_ATTR, organization_bind_is_live
from task_outbox.tenant_units import TenantDatabaseUnitError, tenant_database_unit

__all__ = ["_bind_task_organization_guc"]


@contextmanager
def _bind_task_organization_guc(organization_id) -> Iterator[str]:
    """Bind ``app.org_id`` for ONE short database leg inside a task body.

    Yields the database alias the caller's statements belong on, in BOTH legs,
    so a caller can thread it into ``using=`` or ``transaction.on_commit``.

    THE ALIAS COMES FROM :func:`current_tenant_db_alias` AND NEVER FROM A
    CALLER-SUPPLIED VALUE, and never ``using=None``. Both substrates make the
    accessor answer the delivery's own alias for the duration of the body:
    ``SegmentedTaskOutboxTask._bind_execution_database`` wraps ``self.run()``,
    and ``_bind_tenant_for_task`` yields inside its own bind. The accessor is
    deliberately inert when routing is off or the alias is not a registered
    tenant alias, which is the wanted direction — routing-off means every
    statement IS on the default database, so the bind lands where the rows do.

    GUARDS ON THE IDENTITY, NEVER ON WHETHER THE ALIAS BOUND. The alias binder
    gates on routing while the unit gates on ``rls_enabled()``, and routing-off
    with RLS-on must still bind, so keying on the bind would suppress the GUC in
    exactly that case. ``UUID()`` does not strip whitespace, so the normalized
    value is what gets bound. The identity is normalized through ``UUID()`` HERE
    as well as inside the unit, so the nesting guard below compares a canonical
    value against the canonical value the unit recorded.

    A BLANK IDENTITY SKIPS THE BIND rather than refusing. That leg is
    LOAD-BEARING rather than defensive: it preserves the cell-wide,
    organization-less modes that a few of these callers still support. Binding
    an ambient organization there instead would be residency misplacement, the
    unrecoverable class. A caller whose organization-less mode reads
    organization-scoped rows is NOT closed for the cutover by this helper and
    must record that residual.

    RESTORES THE PRIOR ORGANIZATION CONTEXT ON EVERY EXIT PATH, INCLUDING WHEN
    THE PRIOR VALUE WAS ``None`` AND WHEN THE BODY RAISES.
    :func:`tenant_database_unit` calls ``clear_current_organization()``
    unconditionally in its own ``finally``, and its entry
    ``set_current_organization_id`` also drops the cached organization OBJECT,
    so both context variables are captured BEFORE the unit opens and re-set
    here afterwards. A helper that merely skipped the clear would pass on the
    ``_bind_tenant_for_task`` substrate, where the prior value is ``None``, and
    regress on every segmented delivery.

    DOES NOT SWALLOW OR TRANSLATE ITS TWO REFUSAL TYPES, AND THERE ARE TWO OF
    THEM. On the segmented substrate the delivery disposition belongs to the
    substrate, and a swallowed bind failure would turn a fail-closed refusal
    into a completed delivery with a wrong answer — the exact ``cc_app`` failure
    this binder exists to prevent.

    :class:`~tenancy.rls.TenantDatabaseUnitError` is the obvious one.
    :class:`~tenancy.connection_manager.TenantConnectionError` is the one an
    earlier revision of this guidance omitted, and it is reachable AT WITH-ENTRY:
    ``current_tenant_db_alias()`` is evaluated on the first line of this
    generator's body, and its own refusal raises that type. The two are
    INDEPENDENT ``RuntimeError`` subclasses — ``issubclass`` is false in both
    directions — so a clause naming one does not catch the other, and
    ``tenant_database_unit_on_bound_alias`` translates the first into the second,
    which makes both live in this tree by construction.

    Callers that sit inside a broad ``except Exception`` must either place this
    context so its refusal is raised outside that handler's ``try``, or make

        except (TenantDatabaseUnitError, TenantConnectionError):
            raise

    the handler's FIRST clause. Naming only one type is the shape a prior slice
    shipped, and it leaves the other refusal silently reclassified.

    ``TenantAliasBindError`` IS NOT ONE OF THEM. It is a module-local
    ``RuntimeError`` in another surface entirely, and naming it in such a clause
    is a guaranteed no-op that reads like coverage.

    MUST NOT BE HELD OPEN ACROSS A PROVIDER, MODEL OR NETWORK WAIT. The unit
    holds an open transaction, and under Supavisor's transaction mode an open
    transaction pins a pooler server backend for as long as it is held. It must
    also not ENCLOSE a caller-owned ``transaction.atomic`` whose rows are meant
    to survive a later failure: an enclosed atomic degrades to a savepoint, and
    this unit's own exit calls ``transaction.set_rollback`` when the GUC cleanup
    fails, which would discard writes the caller committed on purpose.
    """

    alias = current_tenant_db_alias()
    raw_identity = str(organization_id or "").strip()
    # THE BLANK-IDENTITY PASSTHROUGH FIRES BEFORE NORMALIZATION, AND THE ORDER IS
    # LOAD-BEARING RATHER THAN STYLISTIC. An empty identity must YIELD, because
    # that leg preserves the cell-wide, organization-less modes a few callers
    # still support. Normalizing first would turn every one of those invocations
    # into a refusal.
    if not raw_identity:
        yield alias
        return
    # NORMALIZED ONCE, HERE, SO THE NESTING GUARD BELOW COMPARES CANONICAL TO
    # CANONICAL. ``tenant_database_unit`` writes the live bind record from its own
    # ``UUID()``-normalized value, so a caller passing an uppercase or unhyphenated
    # UUID used to bind correctly and then fail the identity-match below on every
    # nested leg -- falling to the fail-closed refusal for ONE AND THE SAME
    # organization. Inert for a caller that already holds a ``UUID``; correct
    # hardening for the sixteen later lanes that copy this module.
    #
    # A MALFORMED IDENTITY RAISES ``TenantDatabaseUnitError``, NOT A BARE
    # ``ValueError``, and that is the whole reason this ``except`` exists.
    # ``tenant_database_unit`` already converts the ``ValueError`` on its own
    # path; moving normalization earlier would otherwise let a bare ``ValueError``
    # escape at with-entry, where it is neither type a caller's two-type re-raise
    # clause names -- so a caller inside a broad ``except Exception`` would
    # swallow it and reclassify a residency fault as an ordinary failure.
    try:
        identity = str(UUID(raw_identity))
    except (AttributeError, TypeError, ValueError) as exc:
        raise TenantDatabaseUnitError("organization_id must be a UUID") from exc

    # AN INNER BIND IS ADMITTED ONLY AS A NO-OP OR A REFUSAL, and this leg is
    # LOAD-BEARING rather than an optimisation. MEASURED on this tree: nesting
    # two of these units inside one transaction leaves the OUTER one unbound.
    # ``tenant_database_unit``'s exit calls
    # ``bind_organization_session(None, using=alias)``, which writes an EMPTY
    # ``app.org_id``; the inner unit's ``atomic`` is only a SAVEPOINT of the
    # outer one, so that empty value is what every remaining statement of the
    # outer unit reads. Every statement after an inner bind would run unbound
    # while looking bound.
    #
    # THE NESTING IS NOT HYPOTHETICAL -- the leg placements this module's
    # callers are required to use produce it directly. A unit around
    # ``resolve_crm_provider`` constructs a ``SalesforceClient``, whose
    # ``__init__`` resolves the connection row, which opens its own unit. So
    # without this leg the connection-read bind would DESTROY the provider-
    # resolution bind that encloses it.
    #
    # WHAT THE GUARD KEYS ON, STATED EXACTLY, BECAUSE THE LOOSE VERSION IS THE
    # FAIL-OPEN SHAPE. The condition is CONNECTION-LEVEL BIND-RECORD LIVENESS
    # (:func:`organization_bind_is_live`, ``tenancy/rls.py``) PLUS AN IDENTITY
    # MATCH against the recorded value (:data:`ORG_BIND_RECORD_ATTR`, read
    # through the tenancy module's own exported constant, the same way
    # ``tenancy/org_read_tripwire.py`` reads it). It is NOT "a live ambient
    # organization context". A bare context variable is not proof that anything
    # bound a GUC on this connection. Keying this guard that way would take the
    # no-op leg against a context variable no unit stands behind, bind nothing,
    # and yield as though it had -- reintroducing the exact failure the module
    # exists to prevent. ``tenant_database_unit_if_unbound`` now reads this same
    # connection record, so it is no longer the counter-example it once was;
    # this local binder stays until the consolidation row lands.
    #
    # THREE PRECEDENTS FOR THE IDIOM, so this reads as the house pattern rather
    # than a local invention: ``tenant_database_unit_if_unbound``'s
    # passthrough-or-refusal legs; ``_publish_tenant_database_alias``'s CLEAN
    # NO-OP when the enclosing token already names the same tier and alias; and
    # ``task_outbox/celery.py``'s contract (48), which admits an inner bind only
    # as a no-op or a refusal so a later fence can never run on a different
    # alias than an earlier one.
    #
    # WHY THE PRECISION MATTERS HERE MORE THAN ANYWHERE ELSE: this module is the
    # CANONICAL PROGRAMME COPY, and sixteen later tasks across five surfaces
    # will be verbatim copies of it under five different owners. A loose note
    # here is how a later lane silently reintroduces the nesting defect while
    # correctly following its own contract.
    connection = connections[alias]
    if organization_bind_is_live(connection):
        live_identity = str(getattr(connection, ORG_BIND_RECORD_ATTR, "") or "")
        if live_identity == identity:
            # A live bind record on THIS connection naming THIS organization,
            # inside an open transaction. Yield without opening a unit, so nothing
            # clears the enclosing bind on the way out -- and publish the AMBIENT
            # organization for the body, because the enclosing binder may have
            # bound only the GUC. ``tenancy.scoping``'s managers read the
            # contextvar, so without this a scoped read inside the leg returns
            # ``.none()`` for the organization the connection is bound to.
            with organization_scope(organization_id=identity):
                yield alias
            return
        # A live bind record naming a DIFFERENT organization. Refuse rather
        # than nest: this is residency confusion, and the fail-closed answer is
        # the only safe one.
        raise TenantDatabaseUnitError(
            "a different organization is already bound on this connection; "
            "refusing to nest an organization database unit (fail closed)"
        )

    prior_organization_id = get_current_organization_id()
    prior_organization = get_current_organization()
    try:
        # THE LEG PUBLISHES THE AMBIENT ORGANIZATION TOO, AND THE TWO MUST AGREE.
        # ``tenant_database_unit`` binds ``app.org_id`` on the connection and sets
        # (then clears) the contextvar itself, so the scoped managers and the row
        # policy see the same organization for the body -- which is what stops an
        # ``objects.update_or_create`` here from inserting a row it could not see.
        with tenant_database_unit(identity, using=alias):
            yield alias
    finally:
        # A REAL restore, not a skipped clear. ``set_current_organization``
        # re-publishes the cached object AND its id; the id-only setter is the
        # right call when there was no cached object, including when the prior
        # value was ``None``.
        if prior_organization is not None:
            set_current_organization(prior_organization)
        else:
            set_current_organization_id(prior_organization_id)
