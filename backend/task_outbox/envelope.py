"""Fail-closed broker envelopes for migrated task-outbox task families."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from django.db import connections, transaction

from task_outbox.contracts import (
    OUTBOX_CLOCK_SKEW_ALLOWANCE_SECONDS,
    ReadyEnvelope,
    SlimTicket,
    TenantDbReference,
    WorkLane,
    WorkStatus,
)
from task_outbox.claim import bind_or_confirm_org_scope
from task_outbox.models import TaskOutbox
from tenancy.context import ORGANIZATION_ID_TASK_HEADER
from task_outbox.tenant_units import announce_organization_bind

# ``task`` is reserved by Celery's protocol and is not preserved in
# ``request.headers`` as a custom envelope field. Keep the signed comparison
# separate from transport metadata so real broker delivery can enforce it.
TASK_NAME_HEADER = "x-binah-task-name"
# Small, backward-compatible additions so a lane DLQ (none provisioned yet --
# see the ready-queue consumer) can recover a full ticket straight from native SQS
# MessageAttributes/broker headers without decoding kombu's body serialization.
# Header name pinned in docs/architecture/log.md's 2026-07-24 interface
# decision (shared across the task-dispatcher/task-publisher/dlq-reconciler
# builds), not chosen independently here.
OUTBOX_REF_TASK_HEADER = "binah_outbox_ref"
ENVELOPE_KIND_TASK_HEADER = "envelope_kind"
ENVELOPE_KIND_TICKET = "ticket"
ENVELOPE_KIND_READY = "ready_envelope"
LANE_TASK_HEADER = "lane"
# D22 WS-A: OPTIONAL non-secret tenant-DB routing reference (a JSON string;
# :class:`task_outbox.contracts.TenantDbReference`). Stamped ONLY when a
# publisher supplies a reference, and deliberately kept ADDITIVE and
# NON-mandatory — it is NOT part of the mandatory known-header cross-checks in
# ``parse_migrated_envelope`` / ``parse_ready_envelope``, so an unstamped
# message parses exactly as it does today. Consumed by the flag-gated tenant-DB
# bind path in ``task_outbox/celery.py`` (dormant unless
# ``TASK_OUTBOX_TENANT_DB_BIND_ENABLED``).
DB_REFERENCE_TASK_HEADER = "binah_db_reference"
SEGMENTED_MIGRATED_TASK_NAMES = frozenset(
    {
        # THE NIGHTLY KNOWLEDGE REVIEW LEAF performs its Jev judgment calls
        # between its short tenant database units, so it must run on the
        # segmented base: run() executes outside any transaction and each
        # rollup/proposal/receipt unit commits independently, converging on
        # redelivery through the KnowledgeAccessReceipt request id.
        "organization_knowledge.run_consolidation_for_organization",
        # One bounded reaper pass per delivery. It opens its OWN short tenant
        # unit and its writes must be durable before the post-run outbox fence,
        # which is exactly the contract the segmented base exists for.
        "command_center.tasks.reap_stale_engine_runs_for_organization",
        # One bounded connected-source pull per delivery. It calls provider
        # adapters, so it must never hold a transaction open while waiting on
        # one; each proposal and the checkpoint atomically covering it are
        # durable in their own units, which is the segmented base's contract.
        "connected_sources.run_scheduled_pull_for_organization",
    }
)

#: Every task name this product dispatches THROUGH the outbox. Membership is
#: bidirectional and load-bearing, in both directions:
#:
#: * ``TaskOutboxTask.__call__`` refuses a name in this set unless the delivery is
#:   a broker delivery, so the claim, lease and fences cannot be skipped;
#: * it refuses a name in :data:`SEGMENTED_MIGRATED_TASK_NAMES` that arrives on
#:   the plain base, and ``SegmentedTaskOutboxTask`` refuses the reverse -- a
#:   mismatched base changes transaction semantics silently otherwise;
#: * ``release_due`` takes this set as its ``allowed_task_names`` filter, so a
#:   registered schedule family whose task name is ABSENT here has its rows
#:   admitted and never released. That is a silent stall, which is why
#:   ``task_outbox/tests/test_schedule_family_dispatch.py`` asserts every
#:   registered family's task name is in this set.
#:
#: The source tree's list carried eighty names for surfaces this product does not
#: ship. Keeping them would be worse than removing them: each one is a name the
#: worker would refuse to run under the plain base while the scheduler happily
#: admitted its rows.
MIGRATED_TASK_NAMES = SEGMENTED_MIGRATED_TASK_NAMES | frozenset(
    {
        "organization_knowledge.run_retention_cleanup_for_organization",
        "organization_knowledge.run_graph_snapshot_for_organization",
        "organization_knowledge.run_knowledge_reflection",
        # Registered by the trainer surface's own schedule family. Plain base: the
        # leaf does its work in one tenant transaction and returns a summary.
        "trainer.run_scheduled_recentering_for_organization",
    }
)

#: D25 A8/A9 — the sole ready_queue consumer (task_outbox/publisher.py) and its
#: queue name. ReadyEnvelope carries no task_name of its own (it is the
#: admission trigger, not a ticket), so the target task/queue are fixed here.
#: Must match ``task_outbox.publisher.consume_ready_envelope``'s registered
#: ``@shared_task(name=...)`` exactly (and the ``task_routes`` entry that
#: routes it to :data:`READY_QUEUE_NAME` in ``binah/celery.py``) --
#: task-publisher is built in this repo, not an external routing string.
READY_ENVELOPE_TASK_NAME = "task_outbox.consume_ready_envelope"
READY_QUEUE_NAME = "ready_queue"


class InvalidOutboxEnvelope(ValueError):
    """Raised before publish or execution when a migrated envelope is not exact."""


def sqs_string_message_attribute(value: str) -> dict[str, str]:
    """Build one native SQS ``MessageAttributes`` entry for a string value."""

    return {"DataType": "String", "StringValue": str(value)}


def is_migrated_task(task_name: object) -> bool:
    return isinstance(task_name, str) and task_name in MIGRATED_TASK_NAMES


def is_segmented_migrated_task(task_name: object) -> bool:
    return isinstance(task_name, str) and task_name in SEGMENTED_MIGRATED_TASK_NAMES


def parse_migrated_envelope(
    *,
    task_name: str,
    args: Sequence[object] | None,
    kwargs: Mapping[str, object] | None,
    headers: Mapping[str, object] | None,
) -> SlimTicket:
    """Parse the sole accepted broker body for a migrated task.

    Celery transport metadata may add unrelated headers, but the task and
    organization headers are mandatory and must agree with the ticket. The
    ticket itself remains exactly three fields and is the only positional arg.
    """

    if task_name not in MIGRATED_TASK_NAMES:
        raise InvalidOutboxEnvelope(f"task {task_name!r} is not migrated")
    if not isinstance(args, (list, tuple)) or len(args) != 1:
        raise InvalidOutboxEnvelope("migrated tasks require one slim-ticket positional arg")
    if not isinstance(kwargs, Mapping) or kwargs:
        raise InvalidOutboxEnvelope("migrated tasks require zero keyword args")
    if not isinstance(headers, Mapping):
        raise InvalidOutboxEnvelope("migrated tasks require broker headers")
    try:
        ticket = SlimTicket.from_payload(args[0])  # type: ignore[arg-type]
    except (TypeError, ValueError, AttributeError) as exc:
        raise InvalidOutboxEnvelope(str(exc)) from exc

    header_task = headers.get(TASK_NAME_HEADER)
    header_org = headers.get(ORGANIZATION_ID_TASK_HEADER)
    header_outbox_ref = headers.get(OUTBOX_REF_TASK_HEADER)
    if header_task != task_name or ticket.task_name != task_name:
        raise InvalidOutboxEnvelope("ticket, publish task, and task header must match")
    try:
        normalized_header_org = UUID(str(header_org))
    except (TypeError, ValueError, AttributeError) as exc:
        raise InvalidOutboxEnvelope("organization header must be a UUID") from exc
    if normalized_header_org != ticket.org_id:
        raise InvalidOutboxEnvelope("ticket and organization header must match")
    try:
        normalized_header_outbox_ref = UUID(str(header_outbox_ref))
    except (TypeError, ValueError, AttributeError) as exc:
        raise InvalidOutboxEnvelope("outbox ref header must be a UUID") from exc
    if normalized_header_outbox_ref != ticket.outbox_ref:
        raise InvalidOutboxEnvelope("ticket and outbox ref header must match")
    return ticket


def parse_db_reference(headers: Mapping[str, object] | None) -> TenantDbReference | None:
    """Return the OPTIONAL tenant-DB routing reference stamped on an envelope.

    ADDITIVE and NON-mandatory: an envelope with no
    :data:`DB_REFERENCE_TASK_HEADER` parses to ``None`` (today's behavior for
    every published message), so this never changes how an unstamped message is
    handled. A present-but-malformed header is rejected fail-closed
    (:class:`InvalidOutboxEnvelope`) rather than silently treated as absent, so
    a garbled/forged reference can never masquerade as the trusted-alias path.
    """

    if not isinstance(headers, Mapping):
        return None
    raw = headers.get(DB_REFERENCE_TASK_HEADER)
    if raw is None:
        return None
    try:
        return TenantDbReference.from_header_value(raw)
    except (TypeError, ValueError) as exc:
        raise InvalidOutboxEnvelope(str(exc)) from exc


def validate_publish_envelope(
    *,
    task_name: str,
    args: Sequence[object] | None,
    kwargs: Mapping[str, object] | None,
    headers: Mapping[str, object] | None,
) -> SlimTicket | None:
    """Enforce strict envelopes only for explicitly migrated task families."""

    if not is_migrated_task(task_name):
        return None
    return parse_migrated_envelope(
        task_name=task_name,
        args=args,
        kwargs=kwargs,
        headers=headers,
    )


def release_interactive(
    *,
    organization_id: UUID,
    outbox_ref: UUID,
    task_name: str,
    using: str,
    release_lease_seconds: int = 60,
) -> SlimTicket | None:
    """Release one due interactive row with the database clock.

    Interactive work bypasses the K-bounded drainer, but never bypasses the
    durable row. A mismatched pre-bound RLS scope, stale row, or wrong task
    returns no ticket.
    """

    if task_name not in MIGRATED_TASK_NAMES:
        raise ValueError(f"task {task_name!r} is not migrated")
    if not isinstance(using, str) or not using.strip():
        raise ValueError("using must name a configured database alias")
    if (
        isinstance(release_lease_seconds, bool)
        or not isinstance(release_lease_seconds, int)
        or release_lease_seconds <= 0
    ):
        raise ValueError("release_lease_seconds must be a positive integer")
    connection = connections[using]
    table = connection.ops.quote_name(TaskOutbox._meta.db_table)
    q = connection.ops.quote_name
    # The scope is bound BEFORE this statement (``bind_or_confirm_org_scope``), so
    # the CTE only READS it. Binding inside this UPDATE's own CTE depended on the
    # planner running the CTE before the row policy, which it does not promise:
    # with the table scanned first, the policy read an empty scope and the CTE
    # never ran, so the release matched nothing for a role that does not bypass
    # RLS.
    statement = f"""
        WITH release_scope AS MATERIALIZED (
            SELECT NULLIF(current_setting('app.org_id', true), '') AS org_scope,
                   statement_timestamp() AS released_at
        )
        UPDATE {table} AS work
           SET {q('status')} = %s,
               {q('released_at')} = scope.released_at,
               {q('lease_expires_at')} =
                   scope.released_at + make_interval(secs => %s),
               {q('updated_at')} = scope.released_at
          FROM release_scope AS scope
         WHERE work.{q('id')} = %s
           AND work.{q('organization_id')} = %s
           AND work.{q('organization_id')}::text = scope.org_scope
           AND work.{q('task_name')} = %s
           AND work.{q('lane')} = %s
           AND work.{q('status')} = %s
           AND work.{q('available_at')} <=
               scope.released_at + make_interval(secs => %s)
        RETURNING work.{q('task_name')}, work.{q('organization_id')}, work.{q('id')}
    """
    try:
        # This atomic is the bind SAVEPOINT for a caller already inside an atomic,
        # and the whole unit for one that is not.
        with transaction.atomic(using=using):
            scope = bind_or_confirm_org_scope(connection, organization_id)
            if scope is None:
                # A CONFLICTING scope is bound; nothing was written, so announce
                # nothing (a record for the REQUESTED organization would claim a
                # bind whose GUC holds another tenant).
                return None
            # Announce BEFORE the UPDATE, inside the atomic, so the org-read
            # tripwire sees a live bind when the release statement runs (the
            # record's liveness sentinel goes through ``connection.on_commit``).
            announce_organization_bind(connection=connection, value=scope)
            with connection.cursor() as cursor:
                cursor.execute(
                    statement,
                    [
                        WorkStatus.RELEASED,
                        release_lease_seconds,
                        outbox_ref,
                        organization_id,
                        task_name,
                        WorkLane.INTERACTIVE,
                        WorkStatus.PENDING,
                        # See OUTBOX_CLOCK_SKEW_ALLOWANCE_SECONDS: the row's
                        # `available_at` is stamped by the APPLICATION clock and
                        # this predicate judges it by the DATABASE clock. This is
                        # the only caller that compares the two microseconds after
                        # the stamp is written, so it is the only one a lead
                        # between the clocks can refuse outright.
                        OUTBOX_CLOCK_SKEW_ALLOWANCE_SECONDS,
                    ],
                )
                row = cursor.fetchone()
            if row is None:
                # ZERO ROWS MEANS NO BIND: roll the bind and its record entry back
                # with this atomic.
                raise _NothingReleased
    except _NothingReleased:
        return None
    if connection.in_atomic_block:
        # ANNOUNCE AGAIN AT THE CALLER'S LEVEL. For a caller inside an atomic, the
        # atomic above was a savepoint, and an announcement made inside a released
        # savepoint reads NOT LIVE (``organization_bind_is_live`` requires every
        # recorded savepoint to be open). The returned ``organization_id`` IS the
        # bound scope: the UPDATE confirms ``organization_id::text = org_scope``.
        # A caller outside any atomic gets no announcement: its unit committed and
        # the transaction-local bind ended with it.
        announce_organization_bind(connection=connection, value=str(row[1]))
    return SlimTicket(task_name=row[0], org_id=row[1], outbox_ref=row[2])


class _NothingReleased(Exception):
    """Rolls back the release's bind when the release matched no row."""


def _ticket_message_attributes(
    ticket: SlimTicket,
    *,
    db_reference: TenantDbReference | None = None,
) -> dict[str, dict[str, str]]:
    attributes = {
        TASK_NAME_HEADER: sqs_string_message_attribute(ticket.task_name),
        ORGANIZATION_ID_TASK_HEADER: sqs_string_message_attribute(str(ticket.org_id)),
        OUTBOX_REF_TASK_HEADER: sqs_string_message_attribute(str(ticket.outbox_ref)),
        ENVELOPE_KIND_TASK_HEADER: sqs_string_message_attribute(ENVELOPE_KIND_TICKET),
    }
    if db_reference is not None:
        attributes[DB_REFERENCE_TASK_HEADER] = sqs_string_message_attribute(
            db_reference.to_header_value()
        )
    return attributes


class _ResolvedRoute:
    @staticmethod
    def route(options, *_args, **_kwargs):
        return options


def publish_ticket(
    task: Any,
    ticket: SlimTicket,
    *,
    db_reference: TenantDbReference | None = None,
    **apply_options: object,
):
    """Publish a slim ticket and no durable payload through a Celery task.

    ``db_reference`` is OPTIONAL: when a publisher supplies a
    :class:`TenantDbReference` it is stamped as an ADDITIVE, non-mandatory
    :data:`DB_REFERENCE_TASK_HEADER`; omitting it leaves the published envelope
    byte-identical to before this slice.
    """

    if not is_migrated_task(getattr(task, "name", None)):
        raise InvalidOutboxEnvelope("publisher task is not in the migrated registry")
    headers = dict(apply_options.pop("headers", {}) or {})
    headers[TASK_NAME_HEADER] = ticket.task_name
    headers[ORGANIZATION_ID_TASK_HEADER] = str(ticket.org_id)
    headers[OUTBOX_REF_TASK_HEADER] = str(ticket.outbox_ref)
    headers[ENVELOPE_KIND_TASK_HEADER] = ENVELOPE_KIND_TICKET
    if db_reference is not None:
        headers[DB_REFERENCE_TASK_HEADER] = db_reference.to_header_value()
    message_attributes = dict(apply_options.pop("message_attributes", {}) or {})
    for name, attribute in _ticket_message_attributes(ticket, db_reference=db_reference).items():
        message_attributes.setdefault(name, attribute)
    args = (ticket.to_payload(),)
    kwargs: dict[str, object] = {}
    parse_migrated_envelope(
        task_name=task.name,
        args=args,
        kwargs=kwargs,
        headers=headers,
    )
    app = getattr(task, "app", None)
    router = getattr(getattr(app, "amqp", None), "router", None)
    if router is None:
        raise InvalidOutboxEnvelope("publisher task has no Celery route authority")
    routed_options = router.route(
        dict(apply_options),
        task.name,
        args,
        kwargs,
        task,
    )

    # Celery 5.3 applies task_routes after binding send_task's reserved
    # time_limit/soft_time_limit arguments. If a route carries those same
    # fields, message construction receives each twice and fails before broker
    # publish. No route carries them any more -- the queue budget is a task
    # attribute from the Celery app's queue-profile time-limit annotations -- but a CALLER
    # may still supply them, so resolve the canonical route once, then use a
    # pass-through router while Task.apply_async contributes the task's matching
    # execution options. On this bound path apply_async merges
    # extract_exec_options, whose tuple includes time_limit, so the annotated
    # attribute reaches the published header even with an empty route.
    routed_options["router"] = _ResolvedRoute()
    return task.apply_async(
        args=args,
        kwargs=kwargs,
        headers=headers,
        message_attributes=message_attributes,
        **routed_options,
    )


def _send_task_with_resolved_route(
    celery_app: Any,
    task_name: str,
    *,
    args: tuple,
    kwargs: dict,
    **send_options: object,
):
    """Call ``celery_app.send_task`` with ``task_routes`` resolved exactly once.

    Celery 5.3's ``send_task`` resolves the route *after* binding its own
    reserved ``time_limit``/``soft_time_limit`` parameters; a route carrying
    those same fields makes message construction receive each argument twice
    and raise ``TypeError`` before the broker publish happens at all -- a
    latent bug in the by-name ``send_task`` API itself, not specific to any one
    caller.

    **No route supplies those fields any more.** The per-queue budget is a task
    attribute set by the Celery app's queue-profile time-limit annotations, precisely
    because a route could not carry it. Two consequences worth stating, because
    they look like contradictions otherwise:

    * The ``pop`` below is still load-bearing. ``router.route`` receives the
      CALLER's ``send_options`` and lpmerges them over the route, so a
      caller-supplied ``time_limit`` still lands in ``routed_options``, and the
      pop is the only thing forwarding it into ``send_task``'s named parameter.
      ``test_caller_supplied_time_limits_are_forwarded_once_not_duplicated``
      pins this.
    * This by-name path publishes ``timelimit: [None, None]`` when the caller
      supplies nothing, because there is no bound ``Task`` to merge
      ``extract_exec_options``. The cap is not lost: the worker resolves
      ``time_limit or task.time_limit``, so the annotated attribute applies at
      execution. The bound ``apply_async`` path in ``publish_ticket`` above
      publishes the real numbers in the header instead. Same mechanism, two
      publish paths.
    """

    router = getattr(getattr(celery_app, "amqp", None), "router", None)
    if router is None:
        raise InvalidOutboxEnvelope("celery_app has no route authority")
    routed_options = dict(router.route(dict(send_options), task_name, args, kwargs, None))
    time_limit = routed_options.pop("time_limit", None)
    soft_time_limit = routed_options.pop("soft_time_limit", None)
    routed_options["router"] = _ResolvedRoute()
    return celery_app.send_task(
        task_name,
        args=args,
        kwargs=kwargs,
        time_limit=time_limit,
        soft_time_limit=soft_time_limit,
        **routed_options,
    )


def publish_registered_ticket(
    ticket: SlimTicket,
    *,
    celery_app: Any,
    db_reference: TenantDbReference | None = None,
    **send_options: object,
):
    """Publish a registered ticket without importing its task implementation.

    ``db_reference`` is OPTIONAL and ADDITIVE — see :func:`publish_ticket`.
    """

    if not is_migrated_task(ticket.task_name):
        raise InvalidOutboxEnvelope("ticket task is not in the migrated registry")
    headers = dict(send_options.pop("headers", {}) or {})
    headers[TASK_NAME_HEADER] = ticket.task_name
    headers[ORGANIZATION_ID_TASK_HEADER] = str(ticket.org_id)
    headers[OUTBOX_REF_TASK_HEADER] = str(ticket.outbox_ref)
    headers[ENVELOPE_KIND_TASK_HEADER] = ENVELOPE_KIND_TICKET
    if db_reference is not None:
        headers[DB_REFERENCE_TASK_HEADER] = db_reference.to_header_value()
    message_attributes = dict(send_options.pop("message_attributes", {}) or {})
    for name, attribute in _ticket_message_attributes(ticket, db_reference=db_reference).items():
        message_attributes.setdefault(name, attribute)
    args = (ticket.to_payload(),)
    kwargs: dict[str, object] = {}
    parse_migrated_envelope(
        task_name=ticket.task_name,
        args=args,
        kwargs=kwargs,
        headers=headers,
    )
    return _send_task_with_resolved_route(
        celery_app,
        ticket.task_name,
        args=args,
        kwargs=kwargs,
        headers=headers,
        message_attributes=message_attributes,
        **send_options,
    )


def _ready_envelope_message_attributes(
    envelope: ReadyEnvelope,
    *,
    db_reference: TenantDbReference | None = None,
) -> dict[str, dict[str, str]]:
    attributes = {
        ORGANIZATION_ID_TASK_HEADER: sqs_string_message_attribute(envelope.organization_id),
        LANE_TASK_HEADER: sqs_string_message_attribute(envelope.lane.value),
        ENVELOPE_KIND_TASK_HEADER: sqs_string_message_attribute(ENVELOPE_KIND_READY),
    }
    if db_reference is not None:
        attributes[DB_REFERENCE_TASK_HEADER] = sqs_string_message_attribute(
            db_reference.to_header_value()
        )
    return attributes


def publish_ready_envelope(
    envelope: ReadyEnvelope,
    *,
    celery_app: Any,
    db_reference: TenantDbReference | None = None,
    **send_options: object,
):
    """Publish a ready_queue admission trigger (D25 A9's dispatcher→publisher hop).

    ``ReadyEnvelope`` carries no ``task_name`` of its own — it is the trigger
    for the fixed downstream consumer (:data:`READY_ENVELOPE_TASK_NAME` on
    :data:`READY_QUEUE_NAME`), not a ticket. Sent as two raw positional args
    (``organization_id``, ``lane``) so the consuming task's signature is
    exactly what it needs, mirroring how :func:`publish_registered_ticket`
    publishes without importing the task implementation. Headers/native SQS
    ``MessageAttributes`` mirror the same two fields so a lane DLQ can recover
    a full envelope from broker metadata alone (see the ready-queue consumer).
    """

    if not isinstance(envelope, ReadyEnvelope):
        raise TypeError("envelope must be a ReadyEnvelope")
    headers = dict(send_options.pop("headers", {}) or {})
    headers[ORGANIZATION_ID_TASK_HEADER] = envelope.organization_id
    headers[LANE_TASK_HEADER] = envelope.lane.value
    headers[ENVELOPE_KIND_TASK_HEADER] = ENVELOPE_KIND_READY
    if db_reference is not None:
        headers[DB_REFERENCE_TASK_HEADER] = db_reference.to_header_value()
    message_attributes = dict(send_options.pop("message_attributes", {}) or {})
    for name, attribute in _ready_envelope_message_attributes(
        envelope, db_reference=db_reference
    ).items():
        message_attributes.setdefault(name, attribute)
    args = (envelope.organization_id, envelope.lane.value)
    kwargs: dict[str, object] = {}
    send_options.setdefault("queue", READY_QUEUE_NAME)
    return _send_task_with_resolved_route(
        celery_app,
        READY_ENVELOPE_TASK_NAME,
        args=args,
        kwargs=kwargs,
        headers=headers,
        message_attributes=message_attributes,
        **send_options,
    )


def parse_ready_envelope(
    headers: Mapping[str, object] | None,
    body: Sequence[object],
) -> ReadyEnvelope:
    """Parse the sole accepted ready_queue broker body into a ``ReadyEnvelope``.

    ``body`` is the two-element positional-args sequence
    ``(organization_id, lane)`` that :func:`publish_ready_envelope` sends.
    ``headers`` carries the same two fields (plus ``ENVELOPE_KIND_TASK_HEADER``)
    for broker-metadata-only recovery; when present they
    are cross-checked against the body, mirroring
    :func:`parse_migrated_envelope`'s strictness. A caller with no headers
    (e.g. the plain Celery task invocation this hop is normally driven by)
    may pass an empty mapping.
    """

    if not isinstance(body, (list, tuple)) or len(body) != 2:
        raise InvalidOutboxEnvelope("ready envelope requires exactly two positional args")
    organization_id, lane = body
    try:
        envelope = ReadyEnvelope(organization_id=organization_id, lane=lane)
    except (TypeError, ValueError) as exc:
        raise InvalidOutboxEnvelope(str(exc)) from exc
    if headers:
        header_org = headers.get(ORGANIZATION_ID_TASK_HEADER)
        header_lane = headers.get(LANE_TASK_HEADER)
        org_mismatch = header_org is not None and str(header_org) != envelope.organization_id
        lane_mismatch = header_lane is not None and header_lane != envelope.lane.value
        if org_mismatch or lane_mismatch:
            raise InvalidOutboxEnvelope("ready envelope payload and headers must match")
    return envelope
