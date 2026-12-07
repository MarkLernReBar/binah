"""Every registered schedule family can actually reach a worker.

WHY THIS TEST EXISTS. A schedule family is admitted by the dispatcher and then
RELEASED by ``task_outbox.drain.release_due``, which filters on
``allowed_task_names=MIGRATED_TASK_NAMES``. A family whose ``task_name`` is absent
from that set has its rows admitted and never released: the tick is green, the
heartbeat increments, and the work never runs. Nothing raises, and nothing logs a
refusal -- it is exactly the silent stall this substrate exists to prevent.

The second failure this covers is quieter still: a name that IS released but has
no registered Celery task behind it. The broker accepts the message, the worker
rejects it as unregistered, and the row is re-armed until its attempt ceiling.
"""

from __future__ import annotations

import pytest

from task_outbox.beat_registry import BEAT_TASK_ARGUMENTS
from task_outbox.envelope import MIGRATED_TASK_NAMES, SEGMENTED_MIGRATED_TASK_NAMES
from task_outbox.schedule_registry import iter_schedule_families

pytestmark = pytest.mark.django_db


def test_every_registered_family_is_releasable() -> None:
    families = iter_schedule_families()
    assert families, "no schedule family is registered; the app's ready hook did not run"
    unreachable = sorted(
        family.family_key
        for family in families
        if family.task_name not in MIGRATED_TASK_NAMES
    )
    assert unreachable == [], (
        "these schedule families are admitted but can never be released, because "
        f"their task names are absent from MIGRATED_TASK_NAMES: {unreachable}"
    )


def _task_module_prefixes() -> set[str]:
    """The app labels installed in this process.

    A migrated task's name is prefixed by the app that registers it
    (``organization_knowledge.…``, ``command_center.tasks.…``). A name whose app
    is not installed cannot be registered here and is not this app's defect, so
    the check is scoped to what IS installed -- and it does not weaken for the
    real product, where the knowledge app is installed and every one of its four
    family task names is checked.
    """

    from django.apps import apps

    prefixes: set[str] = set()
    for config in apps.get_app_configs():
        prefixes.add(config.name)
        prefixes.add(config.label)
    return prefixes


def _module_for_task_name(name: str) -> str:
    """The module a drifted task name most likely lives in.

    ``<app>.tasks.<fn>`` and ``<app>.<fn>`` both resolve to ``<app>.tasks`` or
    ``<app>``; trying both is enough for every registration shape in this tree,
    and the import fails loudly rather than silently skipping a name.
    """

    parts = name.split(".")
    if len(parts) >= 3 and parts[1] == "tasks":
        return ".".join(parts[:-1])
    return ".".join(parts[:-1])


def test_migrated_task_names_are_registered_celery_tasks() -> None:
    """A released ticket must land on a task this process can run."""

    import importlib

    from celery import current_app

    current_app.autodiscover_tasks(force=True)
    import command_center.tasks  # noqa: F401 - registers its tasks
    import licensing.tasks  # noqa: F401 - registers its tasks
    import task_outbox.dispatcher  # noqa: F401
    import task_outbox.tasks  # noqa: F401

    installed = _task_module_prefixes()
    # Import the module each installed migrated task claims to live in, so an
    # installed app's tasks are registered before the assertion.
    for name in MIGRATED_TASK_NAMES:
        if not any(name.startswith(prefix + ".") for prefix in installed):
            continue
        for candidate in (_module_for_task_name(name), f"{name.rsplit('.', 1)[0]}.tasks"):
            try:
                importlib.import_module(candidate)
                break
            except ModuleNotFoundError:
                continue

    registered = set(current_app.tasks)
    missing = sorted(
        name
        for name in MIGRATED_TASK_NAMES
        if name not in registered
        and any(name.startswith(prefix + ".") for prefix in installed)
    )
    assert missing == [], (
        "these migrated task names belong to an INSTALLED app but have no registered "
        f"task, so every delivery of them would be rejected as unregistered: {missing}"
    )


def test_segmented_names_are_a_subset_of_migrated_names() -> None:
    assert SEGMENTED_MIGRATED_TASK_NAMES <= MIGRATED_TASK_NAMES


def test_every_declared_beat_task_is_a_migrated_or_plain_task() -> None:
    """A beat entry names a task, and that task must exist.

    ``drain_registered_work`` and friends are plain Celery tasks (they are never
    dispatched through the outbox themselves), so the assertion is that each
    declared name is registered -- not that it is migrated.
    """

    from celery import current_app

    current_app.autodiscover_tasks(force=True)
    import command_center.tasks  # noqa: F401
    import licensing.tasks  # noqa: F401
    import task_outbox.dispatcher  # noqa: F401
    import task_outbox.tasks  # noqa: F401

    registered = set(current_app.tasks)
    missing = sorted(name for name in BEAT_TASK_ARGUMENTS if name not in registered)
    assert missing == [], f"beat entries name tasks that are not registered: {missing}"
