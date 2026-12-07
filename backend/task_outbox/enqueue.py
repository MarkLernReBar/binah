from __future__ import annotations

import json
from datetime import datetime
from fractions import Fraction

from django.db import IntegrityError, connections, transaction
from django.utils import timezone

from task_outbox.contracts import (
    AdmissionClass,
    BoundEffectAuthority,
    BoundEffectAuthorityContract,
    EngineStageBoundEffectAuthority,
    Principal,
    WorkLane,
    WorkStatus,
    canonical_json,
    principal_payload,
    validate_request_hash,
    validate_task_name,
)
from task_outbox.models import TaskOutbox
from task_outbox.tenant_units import announce_organization_bind

ORG_REQUEST_UNIQUE_CONSTRAINT = "taskout_unique_org_request"
PENDING_CAP_RETRY_AFTER_SECONDS = 60
DEFAULT_PENDING_CAPS: dict[WorkLane, int] = {
    WorkLane.DEFAULT_BATCH: 100_000,
    WorkLane.EMAIL_IO: 10_000,
    WorkLane.CRM_IO: 5_000,
    WorkLane.BEAT_FANOUT: 5_000,
    WorkLane.HEAVY_RENDER: 400,
    WorkLane.INTERACTIVE: 1_000,
}
#: The share of a lane's per-org pending cap that BACKGROUND work may fill. The
#: rest stays free for USER_INITIATED work (a rep's Import or Enroll start, a
#: readiness refresh click). A lane that is not in the map keeps share 1.0. The
#: background limit is floor(cap * share), so a cap of 1 leaves background work
#: no room at all.
BACKGROUND_PENDING_SHARE: dict[WorkLane, float] = {
    WorkLane.CRM_IO: 0.8,
}


class EnqueueError(ValueError):
    pass


class EnqueueOutsideTransactionError(EnqueueError):
    pass


class InvalidRequestHashError(EnqueueError):
    pass


class RequestHashCollisionError(EnqueueError):
    pass


class OrganizationDatabaseMismatchError(EnqueueError):
    pass


class PendingCapacityExceeded(EnqueueError):
    """Retryable admission denial for a full tenant/lane pending backlog."""

    def __init__(self, *, lane: WorkLane, cap: int, retry_after: int) -> None:
        self.lane = lane
        self.cap = cap
        self.retry_after = retry_after
        super().__init__(
            f"pending capacity for lane {lane.value!r} is full "
            f"(cap={cap}, retry_after={retry_after})"
        )


def _bind_transaction_organization(*, connection, organization_id) -> None:
    if connection.vendor != "postgresql":
        return
    expected = str(organization_id)
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('app.org_id', true)")
        current = str(cursor.fetchone()[0] or "").strip()
        if current and current != expected:
            raise OrganizationDatabaseMismatchError(
                f"transaction is already bound to organization {current}, not {expected}"
            )
        # Even an equal session-level value is restamped locally so the scope
        # is guaranteed to end with the caller-owned transaction.
        cursor.execute("SELECT set_config('app.org_id', %s, true)", [expected])
    # UNCONDITIONAL BIND, so announce it beside the raw write. The conflict check
    # above raised before the write on any differing scope, so reaching here
    # means the GUC holds ``expected``. The raw set_config STAYS:
    # bind_organization_session no-ops when TENANT_RLS_ENABLED is off, which is
    # the default. The caller owns the atomic (``enqueue_work`` requires it).
    announce_organization_bind(connection=connection, value=expected)


def _integrity_constraint_name(error: IntegrityError) -> str | None:
    diagnostic = getattr(getattr(error, "__cause__", None), "diag", None)
    return getattr(diagnostic, "constraint_name", None)


def _pending_cap(*, lane: WorkLane, override_for_test: int | None) -> int:
    cap = DEFAULT_PENDING_CAPS[lane] if override_for_test is None else override_for_test
    if isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
        raise ValueError("pending cap must be a positive integer")
    return cap


def _admission_limit(*, lane: WorkLane, cap: int, admission_class: AdmissionClass) -> int:
    """The pending depth at which this admission is refused.

    USER_INITIATED work meets the full cap. BACKGROUND work meets
    floor(cap * share), computed exactly so that float rounding cannot move it.
    """

    if admission_class == AdmissionClass.USER_INITIATED:
        return cap
    share = Fraction(str(BACKGROUND_PENDING_SHARE.get(lane, 1.0)))
    return int(cap * share)


def _acquire_intake_mutex(*, connection, organization_id, lane: WorkLane) -> None:
    """Serialize admission for one tenant/lane for the caller transaction.

    This transaction-scoped mutex avoids write skew without locking the shared
    Organization row. The caller's atomic block remains the owner, so a denied
    admission rolls its domain write back with the absent outbox row.
    """

    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT pg_advisory_xact_lock(
                hashtextextended(
                    'task-outbox-intake:' || %s || ':' || %s,
                    0
                )
            )
            """,
            [str(organization_id), lane.value],
        )


def acquire_intake_mutex(*, organization_id: object, lane: WorkLane, using: str) -> None:
    """Take the tenant/lane intake mutex now, ahead of a later :func:`enqueue_work`.

    For a caller that will admit work AFTER it locks domain rows, and must
    therefore take the intake mutex BEFORE those row locks to keep the global
    lock order (``sequences/tests/test_lock_order.py``: CRM_IO intake before
    the enrollment row). The lock is ``pg_advisory_xact_lock``: re-entrant
    within the transaction, so the later :func:`enqueue_work` takes it again at
    no cost, and held to the outermost commit, a savepoint release or rollback
    included.

    It refuses to run outside a transaction, as :func:`enqueue_work` does: in
    autocommit the transaction lock would be released at the end of its own
    statement and protect nothing.
    """

    if not isinstance(using, str) or not using.strip():
        raise ValueError("using must name the owning organization database")
    connection = connections[using]
    if not connection.in_atomic_block:
        raise EnqueueOutsideTransactionError(
            f"acquire_intake_mutex requires an explicit transaction.atomic(using={using!r}) caller"
        )
    try:
        normalized_lane = WorkLane(lane)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"unsupported work lane: {lane!r}") from exc
    _acquire_intake_mutex(
        connection=connection, organization_id=organization_id, lane=normalized_lane
    )


def _normalized_payload(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise TypeError("payload must be a JSON object")
    encoded = canonical_json(payload)
    normalized = json.loads(encoded)
    if "outbox_priority" in normalized or "priority" in normalized:
        raise ValueError("priority is admitted row metadata and must not be supplied in payload")
    return normalized


def _normalized_priority(priority: object) -> int:
    if isinstance(priority, bool) or not isinstance(priority, int):
        raise TypeError("priority must be an integer")
    if not -(2**31) <= priority < 2**31:
        raise ValueError("priority is outside the signed 32-bit range")
    return priority


def _existing_or_collision(
    existing: TaskOutbox | None,
    *,
    admitted: dict,
) -> TaskOutbox | None:
    if existing is None:
        return None
    mismatches = [
        field
        for field in (
            "organization_id",
            "task_name",
            "lane",
            "payload",
            "principal",
            "authority_ref",
            "request_hash",
            "outbox_priority",
            "idempotency_key",
        )
        if getattr(existing, field) != admitted[field]
    ]
    if mismatches:
        raise RequestHashCollisionError(
            "request_hash already identifies different admitted work: " + ", ".join(mismatches)
        )
    return existing


def enqueue_work(
    *,
    organization,
    task_name: str,
    lane: WorkLane | str,
    payload: dict,
    principal: Principal,
    available_at: datetime,
    request_hash: str,
    priority: int,
    using: str,
    idempotency_key: str | None = None,
    authority_ref: BoundEffectAuthorityContract | None = None,
    admission_class: AdmissionClass | str = AdmissionClass.BACKGROUND,
    _pending_cap_override_for_test: int | None = None,
) -> TaskOutbox:
    """Persist work in the caller's owning-database transaction.

    This function deliberately does not publish a ticket or execute work. The
    caller owns the transaction that combines its domain write with this row.

    ``organization`` is read for its IDENTITY ONLY — every reference below is
    ``organization.pk``, never the instance itself.

    D22 DR1 row
    ``dr1_task_outbox_tenant_bind_reads_a_pinned_model_on_the_tenant_alias``:
    this function used to ALSO require ``organization._state.db in (None,
    using)`` and, when that held, re-read the PINNED ``users.Organization`` ON
    ``using`` (via ``task_outbox.tenant_bind.require_colocated_organization``)
    before admitting anything — a co-location proof this function never
    actually needed, since nothing below touches more than ``.pk``. Because
    ``users`` is pinned, that proof fails closed for every dedicated tenant
    until ``PINNED_ORGANIZATION_COLOCATION_ROUTE`` (route (a)) is provisioned
    out of band. It is DROPPED rather than satisfied: pass any already-loaded
    ``organization`` instance, on ANY alias. Residency is the caller's
    decision (:func:`tenancy.connection_manager.tenant_db_binding_from_routing`),
    never this function's to re-verify.

    ``admission_class`` sets how much of the lane's pending cap this work may
    fill: the full cap for USER_INITIATED, floor(cap * share) for BACKGROUND
    (:data:`BACKGROUND_PENDING_SHARE`). The depth counts every pending row of
    the organization and lane, of both classes. An idempotent replay is checked
    first and is not refused.
    """

    if not isinstance(using, str) or not using.strip():
        raise ValueError("using must name the owning organization database")
    connection = connections[using]
    if not connection.in_atomic_block:
        raise EnqueueOutsideTransactionError(
            f"enqueue_work requires an explicit transaction.atomic(using={using!r}) caller"
        )
    if organization.pk is None or organization._state.adding:
        raise ValueError("organization must already exist")
    _bind_transaction_organization(
        connection=connection,
        organization_id=organization.pk,
    )

    normalized_task_name = validate_task_name(task_name)
    try:
        normalized_lane_enum = WorkLane(lane)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"unsupported work lane: {lane!r}") from exc
    normalized_lane = normalized_lane_enum.value
    pending_cap = _pending_cap(
        lane=normalized_lane_enum,
        override_for_test=_pending_cap_override_for_test,
    )
    try:
        normalized_class = AdmissionClass(admission_class)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"unsupported admission class: {admission_class!r}") from exc
    admission_limit = _admission_limit(
        lane=normalized_lane_enum, cap=pending_cap, admission_class=normalized_class
    )
    normalized_payload = _normalized_payload(payload)
    normalized_principal = principal_payload(principal)
    if authority_ref is not None and not isinstance(
        authority_ref,
        (BoundEffectAuthority, EngineStageBoundEffectAuthority),
    ):
        raise TypeError(
            "authority_ref must be a BoundEffectAuthority, "
            "EngineStageBoundEffectAuthority, or None"
        )
    normalized_authority_ref = authority_ref.to_payload() if authority_ref is not None else None
    if not isinstance(available_at, datetime) or timezone.is_naive(available_at):
        raise ValueError("available_at must be a timezone-aware datetime")
    try:
        normalized_hash = validate_request_hash(request_hash)
    except (TypeError, ValueError) as exc:
        raise InvalidRequestHashError(str(exc)) from exc
    if authority_ref is not None and authority_ref.request_hash != normalized_hash:
        raise InvalidRequestHashError(
            "bound effect authority request_hash must match the outbox request_hash"
        )
    normalized_priority = _normalized_priority(priority)
    normalized_idempotency_key = idempotency_key or normalized_hash
    if not isinstance(normalized_idempotency_key, str) or len(normalized_idempotency_key) > 255:
        raise ValueError("idempotency_key must be a string of at most 255 characters")

    admitted = {
        "organization_id": organization.pk,
        "task_name": normalized_task_name,
        "lane": normalized_lane,
        "payload": normalized_payload,
        "principal": normalized_principal,
        "authority_ref": normalized_authority_ref,
        "request_hash": normalized_hash,
        "outbox_priority": normalized_priority,
        "idempotency_key": normalized_idempotency_key,
    }
    existing = (
        TaskOutbox.all_objects.using(using)
        .filter(organization_id=organization.pk, request_hash=normalized_hash)
        .first()
    )
    matched = _existing_or_collision(existing, admitted=admitted)
    if matched is not None:
        return matched

    _acquire_intake_mutex(
        connection=connection,
        organization_id=organization.pk,
        lane=normalized_lane_enum,
    )
    # A matching concurrent admission may have committed while this caller
    # waited for the lane mutex. Idempotent replay always wins over the cap.
    existing = (
        TaskOutbox.all_objects.using(using)
        .filter(organization_id=organization.pk, request_hash=normalized_hash)
        .first()
    )
    matched = _existing_or_collision(existing, admitted=admitted)
    if matched is not None:
        return matched

    pending_depth = (
        TaskOutbox.all_objects.using(using)
        .filter(
            organization_id=organization.pk,
            lane=normalized_lane,
            status__in=(WorkStatus.PENDING, WorkStatus.RETRY_PENDING),
        )
        .count()
    )
    if pending_depth >= admission_limit:
        raise PendingCapacityExceeded(
            lane=normalized_lane_enum,
            cap=admission_limit,
            retry_after=PENDING_CAP_RETRY_AFTER_SECONDS,
        )

    try:
        with transaction.atomic(using=using):
            return TaskOutbox.all_objects.using(using).create(
                **admitted,
                available_at=available_at,
                status=TaskOutbox._meta.get_field("status").default,
            )
    except IntegrityError as exc:
        if _integrity_constraint_name(exc) != ORG_REQUEST_UNIQUE_CONSTRAINT:
            raise
        existing = (
            TaskOutbox.all_objects.using(using)
            .filter(
                organization_id=organization.pk,
                request_hash=normalized_hash,
            )
            .first()
        )
        if existing is None:
            raise
        matched = _existing_or_collision(existing, admitted=admitted)
        if matched is None:  # pragma: no cover - guarded by existing above
            raise exc
        return matched
