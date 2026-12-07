"""Bounded lifetime for RUNNING engine runs.

An ``EngineRun`` row in RUNNING state used to have no lease, no TTL and no age
bound. ``running_engine_run_count`` counted every such row against
``CapacityBudget.max_concurrent_runs`` (which defaults to 1), so a single run
abandoned by a crashed worker throttled its organization's engine permanently:
nothing reaped it, nothing expired it, and no operator action cleared it.

This module owns the one definition of "still alive" that the read model, the
runtime service and the reaper all share, so they cannot drift apart.

Where renewal does and does not happen
--------------------------------------
Only ``runtime_service`` step transitions renew, folded into saves that already
write the run row. The capability door creates and completes ``EngineRunStep``
rows directly and never routes through ``runtime_service``, so a run doing all of
its step work through the door keeps only the lease stamped at creation.

That is survivable rather than ideal, and the bound is narrower than "safe". Such
a run leaves the capacity count after ``capacity_lease_seconds()``, costing at
most one extra admitted run. It is protected from *terminalization* only between
that horizon and ``reap_after_seconds()``: a door-driven run still legitimately
running past 12h, with no non-terminal outbox work to pin it, WOULD be reaped
mid-flight. ``skip_locked`` offers it nothing -- the door locks ``EngineRunStep``
and ``CapabilityInvocationReceipt`` but never takes a row lock on ``EngineRun``,
so the reaper's ``select_for_update`` never contends with it. Its only two
protections are the 12h floor and the outbox fence, which is why both are
load bearing and neither may be weakened without re-reviewing this paragraph.

Hooking the door was reviewed and deliberately deferred -- it makes this a
material-agentic change, and a lanes-owned run is a single open transaction whose
renewal would stay uncommitted and therefore invisible to both the counting query
and the reaper.

If a door hook is ever added it MUST renew BEFORE the door takes its
``EngineRunStep`` lock. ``runtime_service.start_engine_step`` establishes
EngineRun-then-EngineRunStep; renewing after the step lock inverts that ordering
into an ABBA deadlock (Postgres 40P01) against a concurrent step start. It should
also be folded into a save the door already performs rather than added as its own
UPDATE, so a door-driven materialization does not pay an extra round trip per
step. ``lease_expires_at`` is deliberately unindexed (see ``EngineRun.Meta``), so
renewal is HOT-prunable and does not amplify writes -- that is what makes
renewing on every transition affordable in the first place.

Two thresholds, deliberately different
--------------------------------------
Excluding a run from the capacity count is *reversible* -- if the run turns out
to be alive it simply gets counted again on its next heartbeat, and the only
cost is that one extra concurrent run was admitted. Terminalizing a run is
*irreversible*: it settles the run's queued TaskOutbox work and cannot be
undone. The two therefore do not share a number.

``capacity_lease_seconds()``
    Tight (1h default). Governs the capacity count only.

``reap_after_seconds()``
    Derived from the TaskOutbox lane lease tables rather than hand-picked, so it
    tracks env retuning. A task holding a HEAVY_RENDER lane lease may legitimately
    run for its base lease plus its full heartbeat extension -- 12h today -- and
    terminalizing its run mid-flight would cancel viable queued siblings while the
    still-leased RUNNING outbox row fired its external effect anyway. The reaper
    must therefore wait out the longest lease any lane can grant.
"""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

#: Capacity-count lease. Renewed on runtime_service step transitions, so for
#: those runs it bounds the gap between heartbeats rather than total run length.
#: Impacted-surface review set a 900s floor and asked that the default not drop
#: below 3600s without re-review. The floor does NOT rest on a 600s process
#: ceiling: 600s is only the BEAT_FANOUT *base* lease
#: (``task_outbox.celery.LANE_LEASE_SECONDS``), and that lane also grants an 1800s
#: heartbeat extension (``LANE_MAX_LEASE_EXTENSION_SECONDS``), so its real worst
#: case is 2400s. The floor rests instead on what a capacitor run actually is: a
#: single capability call, renewed at each step transition, so 900s bounds the gap
#: between heartbeats with wide margin rather than bounding total run length.
DEFAULT_CAPACITY_LEASE_SECONDS = 3600
MINIMUM_CAPACITY_LEASE_SECONDS = 900

#: Absolute floor for terminalization, matching the 12h transport ceiling that
#: ``task_outbox`` sizes HEAVY_RENDER against (25200s base + 18000s extension).
MINIMUM_REAP_AFTER_SECONDS = 43200

#: Stamped on runs the reaper terminalizes. Machine field only -- impacted-surface
#: review asked that this token never reach product copy.
LEASE_EXPIRED_TERMINAL_REASON = "lease_expired"


def capacity_lease_seconds() -> int:
    """Return the lease window used for capacity accounting."""

    configured = getattr(
        settings,
        "COMMAND_CENTER_ENGINE_RUN_LEASE_SECONDS",
        DEFAULT_CAPACITY_LEASE_SECONDS,
    )
    try:
        seconds = int(configured)
    except (TypeError, ValueError):
        seconds = DEFAULT_CAPACITY_LEASE_SECONDS
    return max(seconds, MINIMUM_CAPACITY_LEASE_SECONDS)


def reap_after_seconds() -> int:
    """Return how long an abandoned run must sit before it may be terminalized.

    Derived from the widest lease any TaskOutbox lane can grant (base plus the
    heartbeat extension cap) so that retuning a lane via env cannot silently make
    the reaper aggressive enough to kill live work.
    """

    widest = 0
    try:
        # Imported lazily: this module is imported by the read model, and
        # task_outbox.celery pulls in the Celery app.
        from task_outbox.celery import (
            LANE_LEASE_SECONDS,
            LANE_MAX_LEASE_EXTENSION_SECONDS,
        )
    except Exception:
        widest = 0
    else:
        for lane, base in LANE_LEASE_SECONDS.items():
            extension = LANE_MAX_LEASE_EXTENSION_SECONDS.get(lane, 0)
            widest = max(widest, int(base) + int(extension))
    return max(widest, MINIMUM_REAP_AFTER_SECONDS)


def next_lease_expiry(now=None):
    """Return the lease expiry to stamp on a run that is alive right now."""

    return (now or timezone.now()) + timedelta(seconds=capacity_lease_seconds())


def live_lease_q(now=None) -> Q:
    """Match RUNNING rows whose lease has NOT lapsed.

    A NULL lease means "never leased" -- rows written before the column existed,
    plus any creation path that bypasses ``create_engine_run``. Those are
    age-bounded on ``created_at`` rather than ``started_at``: the RUNNING
    transitions in ``runtime_service`` save only ``current_step_key``/``status``/
    ``updated_at``, so ``started_at`` is not reliably populated on a RUNNING row,
    while ``created_at`` always is.
    """

    now = now or timezone.now()
    unleased_cutoff = now - timedelta(seconds=capacity_lease_seconds())
    return Q(lease_expires_at__gt=now) | (
        Q(lease_expires_at__isnull=True) & Q(created_at__gt=unleased_cutoff)
    )


def lapsed_lease_q(now=None) -> Q:
    """Match RUNNING rows whose lease HAS lapsed.

    Written out positively rather than as ``~live_lease_q()``. Negating that Q
    would be wrong under SQL three-valued logic: for a NULL lease,
    ``lease_expires_at > now`` evaluates to UNKNOWN, so ``NOT (UNKNOWN OR FALSE)``
    is UNKNOWN and the row silently fails to match -- which would make exactly the
    legacy NULL-lease orphans this change exists to reclaim unreapable.
    """

    now = now or timezone.now()
    unleased_cutoff = now - timedelta(seconds=capacity_lease_seconds())
    return (Q(lease_expires_at__isnull=False) & Q(lease_expires_at__lte=now)) | (
        Q(lease_expires_at__isnull=True) & Q(created_at__lte=unleased_cutoff)
    )


def reapable_q(now=None) -> Q:
    """Match RUNNING rows old enough to terminalize.

    Both conditions must hold: the lease has lapsed (so nothing has heartbeat
    recently), and the run is older than the widest lease any task_outbox work
    lane can grant (so a legitimately long-running task cannot be caught
    mid-flight).
    """

    now = now or timezone.now()
    reap_cutoff = now - timedelta(seconds=reap_after_seconds())
    return lapsed_lease_q(now) & Q(created_at__lte=reap_cutoff)
