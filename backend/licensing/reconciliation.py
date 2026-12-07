"""Overlap-safe orchestration for usage reservation reconciliation."""

from __future__ import annotations

import logging
from datetime import timedelta
from uuid import uuid4

from django.db import DEFAULT_DB_ALIAS, transaction
from django.utils import timezone

from licensing.models import UsageReconciliationCheckpoint
from licensing.services import reconcile_expired_usage_reservations
from task_outbox.tenant_units import TenantDatabaseUnitError

logger = logging.getLogger(__name__)

CHECKPOINT_KEY = "usage_reservations"
DEFAULT_LEASE_SECONDS = 300

#: Marker for the coverage gap below, so a log storm is alertable on RATE.
UNSWEPT_TENANT_ALIASES_MARKER = "licensing usage_reconciliation_unswept_tenant_aliases"

#: Names the authority `roster_size` counts, so a durable record can distinguish
#: "the process knew of no dedicated tenant" from "the cell was fully swept".
ROSTER_SOURCE = "process_local_alias_registry"

#: Recorded when the registry could not be READ at all. Distinct from an empty
#: roster, whose size is a known 0.
UNAVAILABLE_ROSTER_SOURCE = "unavailable"


# ``_unswept_tenant_aliases`` WAS REMOVED HERE, and the history it carried is kept
# because it is the reason this slice exists. It returned the WHOLE registry, which
# was correct while the sweep reached only ``default`` -- every tenant alias really
# was unswept. Once the sweep fans out, that value became a LIE: it reported swept
# aliases as unswept, contradicted ``swept_aliases`` in the same payload, and fired
# ``UNSWEPT_TENANT_ALIASES_MARKER`` on every healthy run. The coverage a reader
# needs is now DERIVED from the single roster read inside ``run_usage_reconciliation``:
# roster minus swept minus failed, and the FULL roster at flag-off, because the
# accessor answers ``default`` for everything there so no tenant alias is reachable.
#
# THE ROSTER IS STILL PROCESS-LOCAL AND HISTORY-DEPENDENT. ``registered_tenant_aliases``
# reads a registry populated ON DEMAND by provisioning, the migrate command and
# per-reference outbox dispatch; NOTHING ENUMERATES THE CELL. So an empty roster means
# this process knew of no dedicated tenant -- NOT that the cell has none. That is why
# ``roster_source`` and ``roster_size`` are recorded beside the coverage lists.

def _claim_checkpoint(*, lease_seconds: int) -> tuple[object, object] | None:
    now = timezone.now()
    # THIS ONE STAYS ON `default` DELIBERATELY, and it is the only licensing atomic that
    # does. (19)+(51): the checkpoint is a CELL-GLOBAL lease keyed on a single row, and
    # cell-global is the whole point -- one reconciliation run per cell at a time. Sending
    # it through `current_tenant_db_alias()` like the metered paths in `services.py` would
    # give every dedicated tenant its OWN checkpoint row in its OWN database, so N tenants
    # would each hold "the" lease simultaneously and the mutual exclusion would be gone
    # silently, with no error to notice. The queryset is pinned to the SAME literal rather
    # than left unqualified: with `users` out of the partition an unqualified `licensing` statement
    # follows the accessor, so leaving it bare would put the lock on a tenant alias while
    # the transaction is held on `default` whenever this ran with a tenant bound. Pinning
    # both makes them agree by construction instead of by luck.
    with transaction.atomic(using=DEFAULT_DB_ALIAS):
        checkpoint, _ = (
            UsageReconciliationCheckpoint.objects.using(DEFAULT_DB_ALIAS)
            .select_for_update()
            .get_or_create(key=CHECKPOINT_KEY)
        )
        if checkpoint.lease_token and checkpoint.lease_expires_at:
            if checkpoint.lease_expires_at > now:
                return None
        token = uuid4()
        checkpoint.status = UsageReconciliationCheckpoint.Status.RUNNING
        checkpoint.lease_token = token
        checkpoint.lease_expires_at = now + timedelta(seconds=max(1, int(lease_seconds)))
        checkpoint.last_started_at = now
        checkpoint.heartbeat_at = now
        checkpoint.save(
            update_fields=[
                "status",
                "lease_token",
                "lease_expires_at",
                "last_started_at",
                "heartbeat_at",
                "updated_at",
            ]
        )
        return checkpoint.pk, token


def _finish_checkpoint(*, checkpoint_id, token, status: str, result: dict) -> None:
    now = timezone.now()
    # Cell-global lease, pinned for the reasons given in `_claim_checkpoint`.
    with transaction.atomic(using=DEFAULT_DB_ALIAS):
        checkpoint = (
            UsageReconciliationCheckpoint.objects.using(DEFAULT_DB_ALIAS)
            .select_for_update()
            .get(pk=checkpoint_id)
        )
        if checkpoint.lease_token != token:
            return
        checkpoint.status = status
        checkpoint.lease_token = None
        checkpoint.lease_expires_at = None
        checkpoint.heartbeat_at = now
        checkpoint.last_completed_at = now
        checkpoint.last_result = dict(result)
        checkpoint.save(
            update_fields=[
                "status",
                "lease_token",
                "lease_expires_at",
                "heartbeat_at",
                "last_completed_at",
                "last_result",
                "updated_at",
            ]
        )


def run_usage_reconciliation(
    *,
    limit: int = 500,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> dict[str, object]:
    """Run one bounded reconciliation batch under a durable expiring lease."""

    bounded_limit = max(1, int(limit))
    claim = _claim_checkpoint(lease_seconds=lease_seconds)
    if claim is None:
        return {"status": "skipped_overlap", "released": 0, "limit": bounded_limit}
    checkpoint_id, token = claim
    try:
        # INITIALISED EMPTY, AND `default` IS CLAIMED ONLY AFTER ITS SWEEP RETURNS.
        # The loop already used that discipline -- it appends an alias only once the
        # call comes back -- and initialising this list to `[DEFAULT_DB_ALIAS]` broke
        # it on the base sweep: a failure there recorded `status: failed` with
        # `released: 0` BESIDE a claim that `default` had been swept. That is the
        # same defect class this slice exists to remove, relocated to the failure
        # path and carried in a field this patch added.
        swept_aliases: list[str] = []
        failed_aliases: list[str] = []
        try:
            released = reconcile_expired_usage_reservations(limit=bounded_limit)
        except TenantDatabaseUnitError:
            # A TENANCY REFUSAL FAILS THE RUN AND IS NOT A PER-ALIAS FAILURE.
            raise
        except Exception:
            # THE BASE SWEEP FAILED. `default` is NAMED as the alias that did not
            # complete, rather than silently absent from both lists.
            failed_aliases.append(DEFAULT_DB_ALIAS)
            raise
        swept_aliases.append(DEFAULT_DB_ALIAS)

        # DERIVED FROM THE SAME READ, NEVER RE-READ. `_unswept_tenant_aliases`
        # returned the WHOLE registry, so a successfully swept tenant was reported
        # as unswept -- the record said `swept_aliases: [default, tenant_a]` and
        # `unswept_tenant_aliases: [tenant_a]` in the same payload, and the
        # alertable marker fired on every healthy fan-out. The complement is the
        # only honest value: what the run did NOT reach. `None` means the roster
        # could not be read, so the question cannot be answered at all.
        unswept: list[str] | None = (
            None
            if roster_size is None
            else sorted(set(roster) - set(swept_aliases) - set(failed_aliases))
        )
        result: dict[str, object] = {
            "status": "succeeded",
            "released": released,
            "limit": bounded_limit,
            # Coverage, not outcome. `released` says what this run did; these say
            # where it looked and where it could not. See _unswept_tenant_aliases
            # AND residual (7): the roster is the PROCESS-LOCAL alias registry, so
            # coverage is process-relative and history-dependent, NOT
            # cell-absolute. An empty or partial registry must never be read as a
            # cell-complete sweep.
            "swept_aliases": sorted(swept_aliases),
            "failed_aliases": sorted(failed_aliases),
            "unswept_tenant_aliases": unswept,
            # WHAT THE ROSTER WAS, not only what was done with it. `roster_source`
            # names the authority, and `roster_size` says how many aliases it held:
            # ZERO means this process knew of no dedicated tenant, which is a very
            # different fact from a fully swept cell. Coverage is therefore
            # PROCESS-RELATIVE AND HISTORY-DEPENDENT, never cell-absolute.
            "roster_source": roster_source,
            "roster_size": roster_size,
        }
        if unswept or roster_size is None:
            # `None` IS FALSY, SO `if unswept:` ALONE SILENTLY SKIPPED THE ONE CASE
            # THE COMMENT ABOVE CLAIMED IT CAUGHT. An unreadable roster means
            # coverage is UNKNOWN, which is exactly what this marker exists to make
            # alertable -- the record is correct either way, but a silent marker
            # would leave the operator with an unflagged unknown.
            # `unswept` MAY BE `None` -- an unreadable roster, where the count and
            # the names are both UNKNOWN. It is rendered as `unknown` rather than
            # crashing the sweep's own reporting path.
            logger.warning(
                "%s count=%s aliases=%s",
                UNSWEPT_TENANT_ALIASES_MARKER,
                "unknown" if unswept is None else len(unswept),
                "unknown" if unswept is None else ",".join(unswept),
            )
    except Exception as exc:
        failure = {
            "status": "failed",
            "released": 0,
            "limit": bounded_limit,
            "error_type": type(exc).__name__,
            # COVERAGE ON THE FAILURE PATH TOO. A tenancy refusal ends the run, so
            # this record is what an operator reads to learn how much of the cell
            # was reached before it stopped -- the same reason the success payload
            # carries these fields.
            "swept_aliases": sorted(swept_aliases),
            "failed_aliases": sorted(failed_aliases),
        }
        _finish_checkpoint(
            checkpoint_id=checkpoint_id,
            token=token,
            status=UsageReconciliationCheckpoint.Status.FAILED,
            result=failure,
        )
        raise
    _finish_checkpoint(
        checkpoint_id=checkpoint_id,
        token=token,
        status=UsageReconciliationCheckpoint.Status.SUCCEEDED,
        result=result,
    )
    return result
