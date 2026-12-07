"""The beat entry for usage-reservation reconciliation, and whether it is on.

A RESERVATION THAT IS NEVER RELEASED HOLDS QUOTA FOREVER. An operation reserves
metered usage before it starts, and releases or consumes it when it finishes; a
worker killed between those two points leaves the reservation behind, and the
tenant's remaining quota silently shrinks. So reconciliation runs on a cadence
rather than on an operator's memory.

THE SCHEDULE ITSELF IS NOT DECLARED HERE. ``task_outbox.beat_registry`` owns the
product's one beat declaration, including this entry, so there is one place to
read what beat fires and one place that refuses an undeclared or conflicting
entry. What lives here is the ENABLE FLAG -- an operator can stop the sweep
without editing code -- and the health reader's names.

The flag defaults ON, unlike the source tree's default-off rollout gate: this
product ships the entry in its beat schedule, and an entry that is scheduled but
disabled is the shape that reads as coverage while reclaiming nothing.
"""

from __future__ import annotations

import os

USAGE_RECONCILIATION_TASK = "licensing.reconcile_usage_reservations"
USAGE_RECONCILIATION_SCHEDULE_NAME = "usage-reservations-reconcile-every-5m"
USAGE_RECONCILIATION_INTERVAL_MINUTES = 5


def usage_reconciliation_beat_enabled() -> bool:
    """Whether the reconciliation sweep should run in this process.

    ``USAGE_RECONCILIATION_BEAT_ENABLED`` set to a false-y word turns it off; an
    unset value leaves it ON. The task itself also no-ops when the flag is off,
    so a beat process and a worker cannot disagree about whether the sweep runs.
    """

    raw = os.environ.get("USAGE_RECONCILIATION_BEAT_ENABLED", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}
