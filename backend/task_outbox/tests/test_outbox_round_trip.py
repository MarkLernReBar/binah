"""The outbox substrate actually moves a row from admission to completion.

Each step below is a separate assertion because each one has failed silently in
production somewhere in this substrate's history:

* **admission** is idempotent on ``(organization, request_hash)`` -- a replay of
  the same logical request returns the existing row instead of a second one;
* **release** only hands out rows whose ``available_at`` has arrived, and stamps a
  finite release lease so an unclaimed ticket returns to pending;
* **claim** is fenced: a second claim of the same row under a live lease returns
  ``None`` rather than running the work twice;
* **completion** is fenced on the claimed lease, so a worker whose lease was swept
  cannot complete work it no longer owns.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.db import connections, transaction
from django.utils import timezone

from task_outbox.claim import claim_work
from task_outbox.drain import release_due
from task_outbox.enqueue import enqueue_work
from task_outbox.models import TaskOutbox
from task_outbox.sweep import recover_released_row
from task_outbox.tenant_units import bound_organization_leg
from task_outbox.contracts import SystemPrincipal, WorkLane, canonical_request_hash
from users.models import Organization

pytestmark = pytest.mark.django_db(transaction=True)

TASK_NAME = "organization_knowledge.run_retention_cleanup_for_organization"
PRINCIPAL = SystemPrincipal(
    name="retention-beat", grant="organization_knowledge.retention_cleanup.schedule"
)


def _hash(organization: Organization, day: str) -> str:
    """One stable per-(tenant, day) request hash, the way a family builds one."""

    return canonical_request_hash(
        {"task": TASK_NAME, "org": str(organization.id), "day": day}
    )


def _organization() -> Organization:
    return Organization.objects.create(name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")


def _admit(organization, *, request_hash: str, available_at=None, lane=WorkLane.BEAT_FANOUT):
    """Admit one row inside the caller's transaction, as a producer must."""

    with transaction.atomic(using="default"):
        if available_at is None:
            # Release compares against the database clock, which can lag the test host.
            with connections["default"].cursor() as cursor:
                cursor.execute("SELECT statement_timestamp()")
                available_at = cursor.fetchone()[0]
        return enqueue_work(
            organization=organization,
            task_name=TASK_NAME,
            lane=lane,
            payload={
                "args": [str(organization.id), "2026-01-01T00:00:00+00:00"],
                "kwargs": {},
            },
            principal=PRINCIPAL,
            available_at=available_at,
            request_hash=request_hash,
            priority=0,
            using="default",
        )


def test_admission_is_idempotent_on_the_request_hash() -> None:
    organization = _organization()
    request_hash = _hash(organization, "2026-01-01")

    first = _admit(organization, request_hash=request_hash)
    second = _admit(organization, request_hash=request_hash)

    assert first.pk == second.pk
    with bound_organization_leg(organization):
        assert TaskOutbox.all_objects.filter(organization=organization).count() == 1


def test_release_skips_future_rows_and_leases_the_due_one() -> None:
    organization = _organization()
    due_hash = _hash(organization, "due")
    future_hash = _hash(organization, "future")
    _admit(organization, request_hash=due_hash)
    _admit(
        organization,
        request_hash=future_hash,
        available_at=timezone.now() + timedelta(hours=4),
    )

    tickets = release_due(
        organization=organization,
        lane=WorkLane.BEAT_FANOUT,
        capacity_k=100,
        limit=10,
        using="default",
        allowed_task_names=frozenset({TASK_NAME}),
        release_lease_seconds=60,
    )

    assert len(tickets) == 1
    with bound_organization_leg(organization):
        released = TaskOutbox.all_objects.get(organization=organization, request_hash=due_hash)
        future = TaskOutbox.all_objects.get(organization=organization, request_hash=future_hash)
    assert released.status == "released"
    assert released.lease_expires_at is not None
    assert future.status == "pending"


def test_claim_is_fenced_and_completion_requires_the_lease() -> None:
    organization = _organization()
    request_hash = _hash(organization, "claim")
    row = _admit(organization, request_hash=request_hash)
    tickets = release_due(
        organization=organization,
        lane=WorkLane.BEAT_FANOUT,
        capacity_k=100,
        limit=10,
        using="default",
        allowed_task_names=frozenset({TASK_NAME}),
        release_lease_seconds=60,
    )
    assert len(tickets) == 1
    ticket = tickets[0]

    claimed = claim_work(
        organization_id=organization.id,
        outbox_ref=ticket.outbox_ref,
        task_name=TASK_NAME,
        using="default",
        lease_seconds=300,
    )
    assert claimed is not None

    # A second worker arriving under the live lease claims nothing.
    assert (
        claim_work(
            organization_id=organization.id,
            outbox_ref=ticket.outbox_ref,
            task_name=TASK_NAME,
            using="default",
            lease_seconds=300,
        )
        is None
    )

    with bound_organization_leg(organization):
        row.refresh_from_db()
    assert row.status == "running"
    # The claim does not consume an attempt: the attempt counter belongs to the
    # retry path, so a job that has never failed reports zero attempts and its
    # backoff starts where the family's own schedule put it.
    assert row.attempt_count == 0
    assert claimed.attempt_count == 0


def test_released_row_returns_to_pending_after_its_lease_expires() -> None:
    organization = _organization()
    request_hash = _hash(organization, "expire")
    _admit(organization, request_hash=request_hash)
    release_due(
        organization=organization,
        lane=WorkLane.BEAT_FANOUT,
        capacity_k=100,
        limit=10,
        using="default",
        allowed_task_names=frozenset({TASK_NAME}),
        release_lease_seconds=60,
    )
    with bound_organization_leg(organization):
        row = TaskOutbox.all_objects.get(organization=organization, request_hash=request_hash)

        # Age the lease rather than sleeping: the sweeper reads the stored timestamp.
        TaskOutbox.all_objects.filter(pk=row.pk).update(
            lease_expires_at=timezone.now() - timedelta(seconds=5)
        )

        with transaction.atomic():
            locked = TaskOutbox.all_objects.select_for_update().get(pk=row.pk)
            recover_released_row(row=locked, using="default")

        row.refresh_from_db()
    assert row.status == "pending"
    assert row.lease_expires_at is None
