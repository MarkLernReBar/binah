"""Per-(organization, lane) release capacity: code defaults plus an org override.

``capacity_k`` is how many tickets of one lane ``release_due`` may hold
RELEASED-or-RUNNING for one organization at a time. ``LANE_CAPACITY`` is the
per-lane DEFAULT. An organization may override it for some lanes through its
own ``Organization.settings`` JSON, under one namespaced key::

    "task_outbox": {
        "lane_capacity": {"heavy-render": 2}
    }

ONE RESOLVER. ``lane_capacity_for`` is the only reader of that override. The
beat sweeper (``task_outbox.tasks.drain_registered_work``), the ready-queue
publisher (``task_outbox.publisher.admit_ready_envelope``) and the immediate path
(``task_outbox.immediate.publish_due_now``) release the same (organization, lane)
pairs, so they must agree on the capacity; each calls this function and none keeps
its own copy.

NO QUERY. The resolver reads ``organization.settings`` from the instance the
caller already holds (the trusted "default"-alias instance in the loops). It
issues no SQL, so it adds no org-read site and needs no tenant bind.

TOLERANT READS, STRICT WRITES. ``settings`` is a plain JSONField that admin and
hand edits can write without validation. A stored value that is not a valid
override is IGNORED on read (the lane falls back to its default, with a
warning), never raised: a bad value must not stop a tenant's drain. Writes go
through ``validate_lane_capacity_overrides`` (used by the
``set_task_outbox_lane_capacity`` management command), which refuses the same
values loudly.

THREE CALLERS, ONE ANSWER. The beat sweeper, the ready-queue publisher and
:func:`task_outbox.immediate.publish_due_now` (every producer that releases its
own rows on commit, outside this package) all resolve capacity here, so an
override applies to every release path at once. CRM_IO is still not in
``OVERRIDABLE_LANES``; adding it no longer needs any call site changed.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from task_outbox.contracts import WorkLane

logger = logging.getLogger(__name__)

#: Per-lane DEFAULT release capacity for one organization.
LANE_CAPACITY = {
    WorkLane.DEFAULT_BATCH: 100,
    # Default 1 (one render in flight per organization). The render worker
    # pool now runs more than one render at a time, so an organization that
    # needs parallel renders sets an override (see the module docstring); the
    # pool is shared by every organization, which is why the default stays 1.
    WorkLane.HEAVY_RENDER: 1,
    WorkLane.CRM_IO: 50,
    WorkLane.EMAIL_IO: 100,
    WorkLane.BEAT_FANOUT: 50,
}

#: ``Organization.settings`` path of the override mapping.
SETTINGS_KEY = "task_outbox"
OVERRIDE_KEY = "lane_capacity"

#: The highest override each lane accepts. A capacity above the bound is
#: refused on write and ignored on read. HEAVY_RENDER is bounded tightly: each
#: released render holds a worker slot for minutes, and the pool is shared.
LANE_CAPACITY_MAX = {
    WorkLane.DEFAULT_BATCH: 500,
    WorkLane.HEAVY_RENDER: 8,
    WorkLane.EMAIL_IO: 500,
    WorkLane.BEAT_FANOUT: 250,
}

#: Lanes an organization may override. Equal to the keys of LANE_CAPACITY_MAX.
OVERRIDABLE_LANES = frozenset(LANE_CAPACITY_MAX)


class LaneCapacityConfigurationError(ValueError):
    """A lane capacity override document is not valid."""


def _validated_capacity(lane: WorkLane, value: Any) -> int:
    # ``bool`` is an ``int`` subclass; ``True`` is not a capacity.
    if isinstance(value, bool) or not isinstance(value, int):
        raise LaneCapacityConfigurationError(
            f"capacity for lane {lane.value!r} must be an integer, got {value!r}"
        )
    maximum = LANE_CAPACITY_MAX[lane]
    if not 1 <= value <= maximum:
        raise LaneCapacityConfigurationError(
            f"capacity for lane {lane.value!r} must be between 1 and {maximum}, got {value}"
        )
    return value


def _overridable_lane(key: Any) -> WorkLane:
    try:
        lane = WorkLane(key)
    except ValueError as exc:
        raise LaneCapacityConfigurationError(f"unknown lane {key!r}") from exc
    if lane not in OVERRIDABLE_LANES:
        raise LaneCapacityConfigurationError(f"lane {lane.value!r} does not accept an override")
    return lane


def validate_lane_capacity_overrides(document: Any) -> dict[str, int]:
    """Return ``document`` normalized, or raise on the first invalid entry.

    The write-side check. Every key must be an overridable lane value (for
    example ``"heavy-render"``) and every value an integer in
    ``1..LANE_CAPACITY_MAX[lane]``. An empty mapping is valid: it clears every
    override.
    """

    if not isinstance(document, Mapping):
        raise LaneCapacityConfigurationError("lane capacity overrides must be a JSON object")
    normalized: dict[str, int] = {}
    for key, value in document.items():
        lane = _overridable_lane(key)
        normalized[lane.value] = _validated_capacity(lane, value)
    return normalized


def stored_lane_capacity_overrides(organization: Any) -> Mapping[str, Any]:
    """Return the raw stored override mapping, or an empty mapping."""

    settings = getattr(organization, "settings", None)
    if not isinstance(settings, Mapping):
        return {}
    namespace = settings.get(SETTINGS_KEY)
    if not isinstance(namespace, Mapping):
        return {}
    overrides = namespace.get(OVERRIDE_KEY)
    return overrides if isinstance(overrides, Mapping) else {}


def lane_capacity_for(organization: Any, lane: WorkLane) -> int:
    """Return the release capacity for ``lane`` in ``organization``.

    The organization's valid override for the lane wins; anything else (no
    override, a lane that does not accept one, a value that is not an integer
    in range) returns ``LANE_CAPACITY[lane]``. Never raises for a stored value;
    raises ``KeyError`` only for a lane with no default at all, the same as
    ``LANE_CAPACITY[lane]``.
    """

    lane = WorkLane(lane)
    default = LANE_CAPACITY[lane]
    if lane not in OVERRIDABLE_LANES:
        return default
    raw = stored_lane_capacity_overrides(organization).get(lane.value)
    if raw is None:
        return default
    try:
        return _validated_capacity(lane, raw)
    except LaneCapacityConfigurationError as exc:
        logger.warning(
            "task-outbox lane capacity override ignored for organization %s: %s",
            getattr(organization, "pk", None),
            exc,
        )
        return default
