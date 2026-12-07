"""Time limits and derived outbox leases for every Research Celery task.

One light module (no Django models) so both the task definitions and the Celery
app's ``task_annotations`` read the SAME numbers. It lives in ``task_outbox`` so
the platform Celery app may read it without importing ``research_engine``;
``research_engine.stage_limits`` re-exports it for the task definitions. That matters: the queue-profile
annotation in ``binah/celery.py`` OVERRIDES a definition-site
``time_limit=``, so before FAULT-2 ``research_engine.run_stage`` really ran under
the ``ai_learning`` queue's 5400 s hard limit while its outbox lease was 900 s.
A slow stage could then be swept and delivered a second time while the first
worker still ran (FAULT-1 row A10). Each limit is a setting, and each lease is
derived from its hard limit plus the outbox sweep interval.
"""

from __future__ import annotations

from .lease_limits import segmented_task_limits

RESEARCH_STAGE_TASK_NAME = "research_engine.run_stage"
RESEARCH_CONTACT_CONTINUATION_TASK_NAME = "research_engine.continue_contact_candidate"
RESEARCH_SUPPLY_CONTINUATION_TASK_NAME = "research_engine.continue_supply_episode"

RESEARCH_STAGE_LIMITS = segmented_task_limits(
    soft_setting="RESEARCH_STAGE_SOFT_TIME_LIMIT_SECONDS",
    hard_setting="RESEARCH_STAGE_HARD_TIME_LIMIT_SECONDS",
    soft_default=840,
    hard_default=900,
)
RESEARCH_CONTACT_CONTINUATION_LIMITS = segmented_task_limits(
    soft_setting="RESEARCH_CONTACT_CONTINUATION_SOFT_TIME_LIMIT_SECONDS",
    hard_setting="RESEARCH_CONTACT_CONTINUATION_HARD_TIME_LIMIT_SECONDS",
    soft_default=840,
    hard_default=900,
)
RESEARCH_SUPPLY_CONTINUATION_LIMITS = segmented_task_limits(
    soft_setting="RESEARCH_SUPPLY_CONTINUATION_SOFT_TIME_LIMIT_SECONDS",
    hard_setting="RESEARCH_SUPPLY_CONTINUATION_HARD_TIME_LIMIT_SECONDS",
    soft_default=840,
    hard_default=900,
)

#: Exact per-task Celery annotations. ``binah/celery.py`` puts these BEFORE
#: the queue-profile fallback, so the queue cannot silently raise a Research
#: task's hard limit above the lease derived from it.
RESEARCH_TASK_ANNOTATIONS = {
    name: {
        "time_limit": limits.hard_time_limit_seconds,
        "soft_time_limit": limits.soft_time_limit_seconds,
    }
    for name, limits in (
        (RESEARCH_STAGE_TASK_NAME, RESEARCH_STAGE_LIMITS),
        (RESEARCH_CONTACT_CONTINUATION_TASK_NAME, RESEARCH_CONTACT_CONTINUATION_LIMITS),
        (RESEARCH_SUPPLY_CONTINUATION_TASK_NAME, RESEARCH_SUPPLY_CONTINUATION_LIMITS),
    )
}
