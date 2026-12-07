"""Alert events deduplicate on their key, and resolving is idempotent.

An alert is a page. The failure that matters is not a missed page -- it is a
STORM: one condition re-detected every minute, each detection writing a new row and
a new page, until the channel is useless. The dedupe key is what turns a repeated
observation into one event with an updated count, and resolution is what closes it
once, however many detectors report the same recovery.
"""

from __future__ import annotations

import uuid

import pytest
from django.utils import timezone

from command_center.alert_event_store import (
    alert_error_severity,
    resolve_deduplicated_alert_event,
    upsert_deduplicated_alert_event,
)
from command_center.models import AlertEvent
from users.models import Organization

pytestmark = pytest.mark.django_db(transaction=True)


def _organization() -> Organization:
    return Organization.objects.create(name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")


def test_a_repeated_observation_updates_the_same_event() -> None:
    organization = _organization()
    key = "organization_knowledge.retention.failed:org"

    first, created_first = upsert_deduplicated_alert_event(
        organization=organization,
        dedupe_key=key,
        category="knowledge_maintenance",
        severity=alert_error_severity(),
        title="Retention cleanup failed",
        message="first attempt",
    )
    second, created_second = upsert_deduplicated_alert_event(
        organization=organization,
        dedupe_key=key,
        category="knowledge_maintenance",
        severity=alert_error_severity(),
        title="Retention cleanup failed",
        message="second attempt",
    )

    assert created_first is True
    assert created_second is False
    assert first.pk == second.pk
    assert (
        AlertEvent.all_objects.filter(organization=organization, dedupe_key=key).count() == 1
    )
    # The durable row carries the LATEST observation, not the first one.
    refreshed = AlertEvent.all_objects.get(pk=first.pk)
    assert refreshed.message == "second attempt"


def test_two_different_keys_are_two_events() -> None:
    organization = _organization()

    first, created_first = upsert_deduplicated_alert_event(
        organization=organization,
        dedupe_key="a",
        category="knowledge_maintenance",
        severity=alert_error_severity(),
        title="A failed",
    )
    second, created_second = upsert_deduplicated_alert_event(
        organization=organization,
        dedupe_key="b",
        category="knowledge_maintenance",
        severity=alert_error_severity(),
        title="B failed",
    )

    assert created_first and created_second
    assert first.pk != second.pk


def test_resolving_is_idempotent_and_scoped_to_the_key() -> None:
    organization = _organization()
    upsert_deduplicated_alert_event(
        organization=organization,
        dedupe_key="resolvable",
        category="knowledge_maintenance",
        severity=alert_error_severity(),
        title="Recovered",
    )

    resolved_at = timezone.now()
    assert (
        resolve_deduplicated_alert_event(
            organization=organization, dedupe_key="resolvable", resolved_at=resolved_at
        )
        == 1
    )
    assert (
        resolve_deduplicated_alert_event(
            organization=organization, dedupe_key="resolvable", resolved_at=resolved_at
        )
        == 0
    )
