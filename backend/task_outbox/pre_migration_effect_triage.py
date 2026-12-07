"""Ticket 2.3 -- pre-migration effect-class triage (findings only).

``task_outbox.tests.test_effect_once.IDEMPOTENCY_RATIONALE`` only accepts an
entry for a task name that is already in
:data:`task_outbox.envelope.MIGRATED_TASK_NAMES`; that is what keeps A6.9's
gate honest (see that module's docstring). Ticket 2.3 originally recorded
findings for four schedule families that were then *candidates* for a future
``task_outbox.schedule_registry`` migration (tickets 5, 6, 7), so their
external-effect class could be settled before anyone migrated them, without
that triage requiring the migration itself just to have somewhere to record
the finding.

All four have since been migrated, each promoting its finding verbatim into
``IDEMPOTENCY_RATIONALE`` per step 2 below and deleting the entry here, per
the invariant ``test_no_finding_key_is_a_migrated_task_name`` in this
module's own test file enforces: ``integrations.tasks.sweep_hubspot_optout_status``,
``integrations.tasks.sweep_salesforce_optout_status``, and
``approval_scheduling.tasks.send_deadline_notifications`` were migrated by
ticket 5.7 (``approaching_deadline_checks`` was likewise promoted earlier by
ticket 4.3, its stale entry here only cleaned up as part of ticket 5.7's
pass); ``command_center.tasks.dispatch_tenant_crm_task_reconciliation`` was
migrated by ticket 5.6, whose new leaf name is
``integrations.tasks.reconcile_crm_manual_step_tasks_for_organization``.

``PRE_MIGRATION_EFFECT_CLASS_FINDINGS`` is therefore currently empty -- there
are no remaining pre-migration candidates. It stays here, rather than being
deleted along with the module, as the holding place for the NEXT family that
needs its external-effect class settled before it is actually migrated.

This module is that somewhere. It is deliberately **not** wired into
``MIGRATED_TASK_NAMES`` or ``IDEMPOTENCY_RATIONALE`` -- doing either would be
a migration, which is out of scope for ticket 2.3. When a follow-up ticket
actually migrates one of these families, that PR should:

1. add the family's real dotted task name to
   :data:`task_outbox.envelope.MIGRATED_TASK_NAMES`, and
2. copy (or re-derive, if the code has moved on) the corresponding entry
   below into ``IDEMPOTENCY_RATIONALE`` -- that dict, not this one, is what
   :mod:`task_outbox.tests.test_effect_once` actually reads.

Every entry here is an AFFIRMATIVE finding, not a hedge: each one states the
family's external-effect class plainly and cites the exact code path that
makes the classification true today. Where a family also has an internal
(local-write) side effect worth knowing about, the entry says so openly
rather than omitting it -- that follows this repo's existing convention
(see ``IDEMPOTENCY_RATIONALE["approval_scheduling.tasks.schedule_pre_generation_jobs"]``
for the "OPEN, RECORDED, NOT HIDDEN" precedent). A finding is only weakened
by a caveat when the caveat is about the *external*-effect classification
itself; a purely local state transition does not weaken a "local-write-only"
or "internal-only" finding.
"""

from __future__ import annotations

#: Findings-only, non-hedged external-effect classification for task
#: identities that are NOT YET in
#: :data:`task_outbox.envelope.MIGRATED_TASK_NAMES`. Keyed by the same
#: dotted ``module.task_name`` (or ``@shared_task(name=...)``) identity used
#: throughout ``task_outbox``. Currently empty -- see the module docstring.
PRE_MIGRATION_EFFECT_CLASS_FINDINGS: dict[str, str] = {}
