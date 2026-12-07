"""The recurring pull is declared, admitted only where it applies, and runnable."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone

import pytest

from connected_sources import services
from connected_sources.schedule_families import (
    SCHEDULED_PULL_CADENCE,
    SCHEDULED_PULL_FAMILY_KEY,
    SCHEDULED_PULL_SCHEDULE_FAMILY,
    SCHEDULED_PULL_TASK_NAME,
)
from task_outbox.envelope import (
    MIGRATED_TASK_NAMES,
    SEGMENTED_MIGRATED_TASK_NAMES,
)
from task_outbox.schedule_registry import iter_schedule_families

from .conftest import tenant


def test_the_family_is_registered_with_the_declared_task_name():
    registered = {
        family.family_key: family for family in iter_schedule_families()
    }
    assert SCHEDULED_PULL_FAMILY_KEY in registered
    family = registered[SCHEDULED_PULL_FAMILY_KEY]
    assert family.task_name == SCHEDULED_PULL_TASK_NAME
    assert family == SCHEDULED_PULL_SCHEDULE_FAMILY


def test_the_task_name_is_registered_as_a_segmented_migrated_task():
    # Both halves are load-bearing: the base refuses a non-segmented name, and the
    # name refuses the plain base. A name in neither set would never be released.
    assert SCHEDULED_PULL_TASK_NAME in SEGMENTED_MIGRATED_TASK_NAMES
    assert SCHEDULED_PULL_TASK_NAME in MIGRATED_TASK_NAMES


def test_the_cadence_is_hourly_from_utc_midnight():
    at = datetime(2026, 3, 4, 17, 30, tzinfo=dt_timezone.utc)
    assert SCHEDULED_PULL_CADENCE.is_due(at) is True
    same_hour = at.replace(minute=5)
    next_hour = at + timedelta(hours=1)
    assert SCHEDULED_PULL_CADENCE.period_key(at) == SCHEDULED_PULL_CADENCE.period_key(same_hour)
    assert SCHEDULED_PULL_CADENCE.period_key(at) != SCHEDULED_PULL_CADENCE.period_key(next_hour)


@pytest.mark.django_db(transaction=True)
def test_a_workspace_without_an_enabled_source_admits_nothing(providers, organizations):
    organization, _other = organizations
    with tenant(organization.id):
        assert list(
            SCHEDULED_PULL_SCHEDULE_FAMILY.candidate_rows(organization, "default")
        ) == []


@pytest.mark.django_db(transaction=True)
def test_an_enabled_consented_source_admits_one_row(providers, organizations):
    organization, _other = organizations
    connection = services.create_connection(
        organization_id=organization.id,
        provider="slack",
        locator="C0FAMILY1",
        token="t",
        share_with_workspace=True,
    )
    with tenant(organization.id):
        candidates = list(
            SCHEDULED_PULL_SCHEDULE_FAMILY.candidate_rows(organization, "default")
        )
    assert len(candidates) == 1
    payload = SCHEDULED_PULL_SCHEDULE_FAMILY.build_payload(organization, candidates[0])
    assert payload == {"args": [], "kwargs": {"organization_id": str(organization.id)}}

    # Disabling it takes the workspace out of the fan-out again.
    services.update_connection(
        organization_id=organization.id, connection_id=connection.id, enabled=False
    )
    with tenant(organization.id):
        assert list(
            SCHEDULED_PULL_SCHEDULE_FAMILY.candidate_rows(organization, "default")
        ) == []


@pytest.mark.django_db(transaction=True)
def test_the_request_hash_is_stable_per_hour_and_organization(organizations):
    organization, _other = organizations
    at = datetime(2026, 3, 4, 9, 0, tzinfo=dt_timezone.utc)
    first = SCHEDULED_PULL_SCHEDULE_FAMILY.build_request_hash(organization, at)
    again = SCHEDULED_PULL_SCHEDULE_FAMILY.build_request_hash(
        organization, at.replace(minute=59)
    )
    next_hour = SCHEDULED_PULL_SCHEDULE_FAMILY.build_request_hash(
        organization, at + timedelta(hours=1)
    )
    assert first == again
    assert first != next_hour
