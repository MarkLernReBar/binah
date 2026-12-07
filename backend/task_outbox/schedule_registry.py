"""Declarative registry of schedule families the dispatcher fans out.

A pure in-process Python registry (a module-level dict) -- no persistence, no
migration, matching the existing ``tenancy/registry.py`` ``InstanceProfile``
style. Registration happens once, typically at Django app-ready time; the
dispatcher's ``schedule_fanout_shard`` beat task iterates every registered
family for every tenant ref it owns this tick.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from threading import RLock
from typing import Any, Callable, Iterable, Iterator

from django.utils import timezone

from task_outbox.contracts import Principal, WorkLane
from task_outbox.fanout import DueRowAdmission


@dataclass(frozen=True, slots=True)
class ScheduleFamily:
    """One named, registered schedule source the fan-out beat drives.

    ``candidate_rows(organization, using)`` yields whatever per-family
    candidate objects make sense for that family (schedule rows, or a single
    sentinel candidate for a family with no persisted per-tenant schedule
    model); ``is_due(candidate)`` filters them; the three ``build_*``
    callables turn a due candidate into the pieces
    :func:`due_rows_for_family` needs to admit a :class:`DueRowAdmission`.
    """

    family_key: str
    task_name: str
    lane: WorkLane
    candidate_rows: Callable[[Any, str], Iterable[Any]]
    is_due: Callable[[Any], bool]
    build_payload: Callable[[Any, Any], dict]
    build_request_hash: Callable[[Any, Any], str]
    build_principal: Callable[[Any, Any], Principal]
    priority: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.family_key, str) or not self.family_key.strip():
            raise ValueError("family_key must be a non-blank string")
        try:
            lane = WorkLane(self.lane)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"unsupported work lane: {self.lane!r}") from exc
        if lane == WorkLane.INTERACTIVE:
            # Same posture as admit_due_rows_for_tenant's identical guard and
            # release_due's precedent: interactive work bypasses scheduled
            # fan-out entirely, so catch this family-definition bug at
            # registration time, not only when a beat tick runs it.
            raise ValueError(
                "ScheduleFamily does not support the interactive lane -- "
                "interactive work bypasses scheduled fan-out entirely"
            )
        object.__setattr__(self, "lane", lane)
        for name in ("candidate_rows", "is_due", "build_payload", "build_request_hash", "build_principal"):
            if not callable(getattr(self, name)):
                raise TypeError(f"{name} must be callable")
        if isinstance(self.priority, bool) or not isinstance(self.priority, int):
            raise TypeError("priority must be an integer")


class DuplicateScheduleFamilyError(ValueError):
    """Raised when a different family tries to reuse an already-registered key."""


_FAMILIES: dict[str, ScheduleFamily] = {}
_FAMILIES_LOCK = RLock()


def register_schedule_family(family: ScheduleFamily) -> None:
    """Register the sole schedule family for ``family.family_key``.

    Re-registering an identical family (e.g. Django app-ready re-import) is
    idempotent; registering a different family under the same key fails
    rather than silently replacing it.
    """

    if not isinstance(family, ScheduleFamily):
        raise TypeError("family must be a ScheduleFamily")
    with _FAMILIES_LOCK:
        existing = _FAMILIES.get(family.family_key)
        if existing is not None and existing != family:
            raise DuplicateScheduleFamilyError(
                f"a different schedule family is already registered for "
                f"{family.family_key!r}"
            )
        _FAMILIES[family.family_key] = family


def iter_schedule_families() -> tuple[ScheduleFamily, ...]:
    with _FAMILIES_LOCK:
        return tuple(_FAMILIES.values())


def due_rows_for_family(family: ScheduleFamily) -> Callable[[Any, str], Iterable[DueRowAdmission]]:
    """Adapt a :class:`ScheduleFamily` into the ``due_rows`` callable
    :func:`task_outbox.fanout.admit_due_rows_for_tenant` expects.

    Every yielded row is due *now* by construction: ``is_due`` has already
    filtered candidates down to due ones, so there is nothing left to delay --
    a family with a genuinely future cadence encodes that in its own
    ``candidate_rows``/``is_due`` (only yielding/admitting a candidate once
    its own due time has arrived), not in this adapter.
    """

    def _due_rows(organization: Any, using: str) -> Iterable[DueRowAdmission]:
        now = timezone.now()
        for candidate in family.candidate_rows(organization, using):
            if not family.is_due(candidate):
                continue
            yield DueRowAdmission(
                task_name=family.task_name,
                lane=family.lane,
                payload=family.build_payload(organization, candidate),
                principal=family.build_principal(organization, candidate),
                available_at=now,
                request_hash=family.build_request_hash(organization, candidate),
                priority=family.priority,
            )

    return _due_rows


def family_admitted_for_current_profile(
    *,
    learning_cell_eligible: bool = False,
    override_setting_name: str | None = None,
) -> bool:
    """The one family-agnostic learning-profile admission gate.

    Call this from a ScheduleFamily's ``is_due``/``candidate_rows`` callable --
    i.e. where the registry is CONSUMED by ``task_outbox.dispatcher``'s
    ``schedule_fanout_shard`` -- never from ``AppConfig.ready()``. Registration
    (``iter_schedule_families()``) must stay identical between a beat process
    and a worker process; only ADMISSION may vary, by the READING process's own
    ``settings.IS_LEARNING_CELERY_PROFILE``.

    ``override_setting_name``, when given, names a Django setting that already
    folds "operator override beats the profile-derived default" into one
    resolved boolean via ``config()`` (see settings.py's
    SEQUENCES_CONTENT_PROPOSAL_SCHEDULING_ENABLED /
    APPROVAL_PRE_GENERATION_SCHEDULING_ENABLED for the pattern) -- this
    function simply reads it, unconditionally.

    Without an override setting, ``learning_cell_eligible`` records -- once,
    explicitly, per family -- whether that family is safe to run with no
    outbound send/sync side effects in a learning-only cell, the same judgement
    the Celery app's ``LEARNING_ONLY_BEAT_SCHEDULE`` membership encodes
    per legacy (non-registry) family. Default is False: a new family does NOT
    run in a learning-only cell unless it explicitly opts in.
    """

    from django.conf import settings

    if override_setting_name is not None:
        return bool(getattr(settings, override_setting_name))
    # A LEARNING CELL IS A SOURCE-TREE DEPLOYMENT MODE. It exists so a staging
    # cell can run schedules that produce no outbound sends or CRM writes. This
    # product has no such mode and no outbound provider to protect, so the answer
    # is "not a learning cell" -- read with a default rather than assumed, so a
    # deployment that later adds the flag gets the source's behaviour unchanged.
    if not getattr(settings, "IS_LEARNING_CELERY_PROFILE", False):
        return True
    return bool(learning_cell_eligible)


@contextmanager
def override_schedule_families_for_test(*families: ScheduleFamily) -> Iterator[None]:
    """Temporarily replace the registry with exactly ``families`` for a test."""

    with _FAMILIES_LOCK:
        previous = dict(_FAMILIES)
        _FAMILIES.clear()
        for family in families:
            _FAMILIES[family.family_key] = family
    try:
        yield
    finally:
        with _FAMILIES_LOCK:
            _FAMILIES.clear()
            _FAMILIES.update(previous)
