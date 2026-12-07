"""Redis ``due_schedule`` ZSET: a fail-open hint for the dispatcher's 60s sweep.

This is a hint only, never authoritative (A10-M-b: it is explicitly NOT the
D25 "Tier-2 schedule-index" valve, which would be a genuinely new, durable,
authoritative structure if ever built). A lost or unreachable Redis falls back
to the dispatcher's hourly backstop scan, which reads the tenant DB directly.

Reuses the existing dedicated ``TENANT_FAIRNESS_REDIS_URL`` (see
``tenancy/redis_fairness.py``) rather than adding a fourth Redis URL -- both
are cross-worker, fail-open, broker-independent Redis usages with the same
operational posture.
"""

from __future__ import annotations

import logging
from datetime import datetime
from uuid import UUID

from django.conf import settings
from django.utils import timezone

from task_outbox.contracts import WorkLane

logger = logging.getLogger(__name__)

DUE_SCHEDULE_KEY = "due_schedule"
POP_LIMIT = 10_000

# ZRANGEBYSCORE + ZREM in one round trip so a concurrent sweeper can never pop
# and lose track of the same member; the caller's own single-flight lock is
# not the only thing preventing a double-publish.
_POP_DUE_SCHEDULE_MEMBERS_SCRIPT = """
local members = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, ARGV[2])
if #members > 0 then
    redis.call('ZREM', KEYS[1], unpack(members))
end
return members
"""


def _redis_client():
    """The due-schedule hint client, or ``None`` to skip hinting entirely.

    Deliberately its OWN SETTING (``DUE_SCHEDULE_REDIS_URL``), whose default is
    the broker's URL because this deployment runs one Redis. The hint is an
    optimisation, not a queue: if the URL is unset or the client cannot be built,
    this answers ``None`` and every caller skips hinting, which the hourly
    backstop scan already covers.

    ``socket_connect_timeout`` is set because the alternative is a beat tick
    blocked on a dead Redis: the hint is fail-open by design and must fail
    quickly rather than hold the caller.
    """

    url = str(
        getattr(settings, "DUE_SCHEDULE_REDIS_URL", "")
        or getattr(settings, "CELERY_BROKER_URL", "")
        or ""
    ).strip()
    if not url:
        return None
    try:
        import redis

        return redis.Redis.from_url(
            url,
            decode_responses=True,
            socket_timeout=2.0,
            socket_connect_timeout=2.0,
        )
    except Exception:  # noqa: BLE001 - an unusable client means "no hints"
        logger.warning(
            "task-outbox due-schedule hints disabled: the Redis client could not be built",
            exc_info=True,
        )
        return None


def due_schedule_member(*, organization_id: UUID | str, lane: WorkLane | str) -> str:
    lane_value = WorkLane(lane).value
    return f"{organization_id}:{lane_value}"


def record_due_schedule_hint(
    *,
    organization_id: UUID | str,
    lane: WorkLane | str,
    available_at: datetime,
) -> None:
    """Best-effort hint that one (organization, lane) is due at ``available_at``.

    ``ZADD ... LT CH`` only updates the member's score if ``available_at`` is
    earlier than whatever is already recorded, so repeated re-arms of the same
    row never move its due time later. Fail-open: any Redis error (including
    no client being configured/reachable) is swallowed and returns silently --
    the hourly backstop scan is the durable safety net if this hint is lost.

    Silently ignores the interactive lane: interactive work bypasses this
    entire path (direct-publish-on-commit), and the sweep's own
    ``ReadyEnvelope`` construction rejects it -- a stray hint from an existing
    legitimate interactive-row retry (``celery.py``'s ``_fenced_rearm``,
    ``sweep.py``'s own running-row recovery) must never end up in the ZSET
    only to crash the 60s sweep later.
    """

    if not isinstance(available_at, datetime) or timezone.is_naive(available_at):
        raise ValueError("available_at must be a timezone-aware datetime")
    if WorkLane(lane) == WorkLane.INTERACTIVE:
        return
    client = _redis_client()
    if client is None:
        return
    member = due_schedule_member(organization_id=organization_id, lane=lane)
    try:
        client.zadd(DUE_SCHEDULE_KEY, {member: available_at.timestamp()}, lt=True, ch=True)
    except Exception:
        logger.warning("due_schedule hint write failed", exc_info=True)


def pop_due_schedule_members(now: datetime) -> list[tuple[str, str]]:
    """Atomically pop every ``(organization_id, lane)`` member due at/before ``now``.

    Returns an empty list (never raises) when Redis is unreachable or the read
    itself fails -- fail-open to the hourly backstop scan. Bounded to
    ``POP_LIMIT`` per call; logs (never raises) if a batch is truncated so an
    operator can see the sweep falling behind.
    """

    if not isinstance(now, datetime) or timezone.is_naive(now):
        raise ValueError("now must be a timezone-aware datetime")
    client = _redis_client()
    if client is None:
        return []
    try:
        raw_members = client.eval(
            _POP_DUE_SCHEDULE_MEMBERS_SCRIPT,
            1,
            DUE_SCHEDULE_KEY,
            now.timestamp(),
            POP_LIMIT,
        )
    except Exception:
        logger.warning("due_schedule sweep read failed", exc_info=True)
        return []

    members = raw_members or []
    if len(members) >= POP_LIMIT:
        logger.warning(
            "due_schedule sweep hit its bounded LIMIT of %s -- the sweep may be falling behind",
            POP_LIMIT,
        )
    parsed: list[tuple[str, str]] = []
    for raw in members:
        text = raw if isinstance(raw, str) else raw.decode("utf-8")
        organization_id, separator, lane = text.partition(":")
        if not separator or not organization_id or not lane:
            logger.warning("due_schedule sweep discarded a malformed member: %r", text)
            continue
        parsed.append((organization_id, lane))
    return parsed
