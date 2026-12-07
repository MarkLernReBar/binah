"""Bounded, best-effort observation of Recent changes; never a product decision."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from functools import wraps
from typing import TYPE_CHECKING, Literal, ParamSpec, TypedDict, TypeVar
from uuid import UUID

from django.conf import settings
from tenancy.context import organization_scope

if TYPE_CHECKING:
    from ._wiki_catalog_sources import ClaimProgress, Selector, VerificationProgress
    from .wiki_catalog_contracts import RevisionRef, _CatalogEvent
    from .wiki_catalog_pages import ChangesState

Phase = Literal[
    "deadline_setup",
    "read",
    "identity",
    "open_fingerprint",
    "open_guard",
    "restore",
    "work",
    "close_fingerprint",
    "close_guard",
    "save",
    "cleanup",
]
Stage = Literal[
    "none",
    "candidate",
    "historical",
    "current",
    "head",
    "select",
    "visibility",
    "members",
    "claims",
    "histories",
    "native_hash",
    "native_compare",
    "selected",
    "claim",
    "render",
]
Stop = Literal[
    "not_reached",
    "pre_work_yield",
    "unit_check_yield",
    "sql_yield",
    "unchanged_unit",
    "resource_pause",
    "admission_pause",
    "row_budget",
    "limit",
    "library_empty",
    "no_authorized_events",
    "window_exhausted",
    "eof",
    "essential_failure",
    "coherence_refusal",
    "authorization_refusal",
    "invalid_request",
    "upstream_failure",
    "cancelled",
]
SqlKind = Literal[
    "application_sql", "transaction_sql", "timeout_set_sql", "timeout_read_sql"
]
Outcome = Literal["returned", "exception", "cancelled"]
PHASES: tuple[Phase, ...] = (
    "deadline_setup",
    "read",
    "identity",
    "open_fingerprint",
    "open_guard",
    "restore",
    "work",
    "close_fingerprint",
    "close_guard",
    "save",
    "cleanup",
)
STAGES: tuple[Stage, ...] = (
    "none",
    "candidate",
    "historical",
    "current",
    "head",
    "select",
    "visibility",
    "members",
    "claims",
    "histories",
    "native_hash",
    "native_compare",
    "selected",
    "claim",
    "render",
)
MAX_US = 2**63 - 1
MAX_COUNT = 1_000_000
logger = logging.getLogger(__name__)
P = ParamSpec("P")
T = TypeVar("T")


@dataclass(slots=True)
class SqlSample:
    count: int = 0
    elapsed_us: int = 0


@dataclass(slots=True)
class PhaseSample:
    phase: Phase
    status: Literal["not_started", "completed", "interrupted"] = "not_started"
    elapsed_us: int = 0
    application_sql: SqlSample = field(default_factory=SqlSample)
    transaction_sql: SqlSample = field(default_factory=SqlSample)
    timeout_set_sql: SqlSample = field(default_factory=SqlSample)
    timeout_read_sql: SqlSample = field(default_factory=SqlSample)


class SqlRecord(TypedDict):
    count: int
    elapsed_us: int


class PhaseRecord(TypedDict):
    phase: Phase
    status: Literal["not_started", "completed", "interrupted"]
    elapsed_us: int
    application_sql: SqlRecord
    transaction_sql: SqlRecord
    timeout_set_sql: SqlRecord
    timeout_read_sql: SqlRecord


class Correlation(TypedDict):
    kind: Literal["response_request_id", "service_request_id"]
    value: str


class LogicalProgress(TypedDict):
    before: str | None
    after: str | None
    changed: bool | None


class RecentChangesTrace(TypedDict):
    schema: Literal["recent_changes_trace.v1"]
    correlation: Correlation | None
    continuation: bool
    outcome: Outcome
    observer_status: Literal["complete", "degraded"]
    total_us: int
    prepared_us: int | None
    entry_work_window_us: int | None
    completed_units: int
    attempted_rank: Literal[0, 1, 2, 3, 4] | None
    attempted_stage: Stage
    work_stop: Stop
    terminal_stop: Stop
    progress: LogicalProgress
    phases: list[PhaseRecord]
    saturated: bool


def diagnostic(method: Callable[P, T]) -> Callable[P, T | None]:
    @wraps(method)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> T | None:
        observer = args[0]
        assert isinstance(observer, ChangesTrace)
        if not observer.enabled:
            return None
        try:
            return method(*args, **kwargs)
        except Exception:  # noqa: BLE001 - diagnostic failure cannot replace the product outcome
            observer.degraded = True
            return None

    return guarded


class ProjectionUnavailable(ValueError):
    """Unknown or excessive logical state is not evidence of equality."""


class LogicalProjection:
    def __init__(self) -> None:
        self.mac = hmac.new(settings.SECRET_KEY.encode(), digestmod=hashlib.sha256)
        self.size = 0
        self.scalar("recent_changes.logical.v2")

    def scalar(self, value: object) -> None:
        if value is None:
            encoded = b"n"
        elif type(value) is bool:
            encoded = b"b1" if value else b"b0"
        elif type(value) is int:
            if value.bit_length() > 128:
                raise ProjectionUnavailable
            encoded = b"i" + str(value).encode("ascii")
        elif type(value) is str:
            if len(value) > 4096:
                raise ProjectionUnavailable
            encoded = b"s" + value.encode("utf-8")
        elif type(value) is UUID:
            encoded = b"u" + value.bytes
        elif type(value) is datetime:
            encoded = b"d" + value.isoformat().encode("ascii")
        else:
            raise ProjectionUnavailable
        if len(encoded) > 4096 or self.size + len(encoded) + 4 > 65536:
            raise ProjectionUnavailable
        self.size += len(encoded) + 4
        self.mac.update(len(encoded).to_bytes(4, "big"))
        self.mac.update(encoded)

    def fields(self, value: object, names: tuple[str, ...]) -> None:
        # Fail closed on a future checkpoint field instead of declaring equality.
        if set(type(value).model_fields) != set(names):
            raise ProjectionUnavailable
        for name in names:
            self.scalar(getattr(value, name))

    def revision(self, value: RevisionRef | None) -> None:
        from . import wiki_catalog_contracts as wire

        if value is None:
            self.scalar(None)
        elif type(value) is wire.AcceptedClaim:
            self.fields(value, ("kind", "revision_id"))
        elif type(value) is wire.ArticleRevision:
            self.fields(value, ("kind", "subject_key", "revision_number"))
        elif type(value) is wire.NativeRevision:
            self.fields(value, ("kind", "page_id", "revision_id", "version"))
        elif type(value) is wire.DocumentRevision:
            self.fields(value, ("kind", "subject_key", "document_kind", "revision"))
        else:
            raise ProjectionUnavailable

    def event(self, value: _CatalogEvent | None) -> None:
        if value is None:
            self.scalar(None)
            return
        if set(type(value).model_fields) != {
            "canonical_address",
            "id",
            "created_at",
            "rank",
            "page_key",
            "revision",
            "actor",
            "is_current",
            "native_change",
        }:
            raise ProjectionUnavailable
        self.scalar("event")
        for part in (value.id, value.created_at, value.rank, value.page_key):
            self.scalar(part)
        self.revision(value.revision)
        # Actor attribution is not a work coordinate. Currentness is a checkpoint.
        self.scalar(value.canonical_address)
        self.scalar(value.is_current)
        self.scalar(value.native_change)

    def claim(self, value: ClaimProgress | None) -> None:
        self.scalar(value is not None)
        if value is not None:
            self.fields(
                value,
                (
                    "revision_id",
                    "historical",
                    "input_position",
                    "evidence_after",
                    "input_evidence_after",
                ),
            )

    def selector(self, value: Selector) -> None:
        if set(type(value).model_fields) != {"page_key", "revision"}:
            raise ProjectionUnavailable
        self.scalar(value.page_key)
        self.revision(value.revision)

    def verification(self, value: VerificationProgress | None) -> None:
        self.scalar(value is not None)
        if value is None:
            return
        names = (
            "phase",
            "alias_from",
            "stage",
            "after",
            "active_id",
            "ordinal",
            "offset",
            "field",
            "count",
            "first_id",
            "source_id",
            "digest",
            "comparison_equal",
            "body_compared",
            "nested_after",
            "recheck_after",
            "latest_id",
            "current_digest",
            "member_scan_after",
        )
        if set(type(value).model_fields) != {*names, "selector", "claim", "role_resolution"}:
            raise ProjectionUnavailable
        # Role resolution (#3507) is clock-stamped overlay state for a member that names a
        # native page. Its absence is a checkpoint; its presence is not yet projected, so it
        # is unknown rather than declared equal.
        if value.role_resolution is not None:
            raise ProjectionUnavailable
        self.selector(value.selector)
        for name in names:
            self.scalar(getattr(value, name))
        self.claim(value.claim)

    def state(self, value: ChangesState) -> str:
        envelope = {
            "identity_format",
            "chain_deadline",
            "observed_at",
            "operation",
            "query_hash",
            "grants_hash",
            "fingerprint",
            "physical_guard",
            "recheck_after",
            "progress",
            "facet_progress",
            "reader",
            "binding",
            "previous_token",
            "link_fields",
        }
        logical = {
            "heads",
            "head_ready",
            "accepted_candidate",
            "after_time",
            "after_rank",
            "after_id",
            "active",
            "event_verified",
            "native_page",
            "native_current",
            "verification",
            "claim",
            "scanned_events",
            "authorized_events",
        }
        if set(type(value).model_fields) != envelope | logical:
            raise ProjectionUnavailable
        # These envelope slots are unused by ChangesState. Unexpected use is unknown.
        if (
            any(
                getattr(value, name) is not None
                for name in (
                    "progress",
                    "facet_progress",
                    "reader",
                    "binding",
                )
            )
            or value.link_fields
        ):
            raise ProjectionUnavailable
        if len(value.heads) != 5 or len(value.head_ready) != 5:
            raise ProjectionUnavailable
        for head, ready in zip(value.heads, value.head_ready, strict=True):
            self.event(head)
            self.scalar(ready)
        self.fields(
            value.accepted_candidate,
            (
                "stage",
                "after_time",
                "after_id",
                "id",
                "projection_id",
                "created_at",
            ),
        )
        for part in (
            value.after_time,
            value.after_rank,
            value.after_id,
            value.event_verified,
            value.native_page,
            value.native_current,
            value.scanned_events,
            value.authorized_events,
        ):
            self.scalar(part)
        self.event(value.active)
        self.verification(value.verification)
        self.claim(value.claim)
        return self.mac.hexdigest()


class ChangesTrace:
    def __init__(self, continuation: bool, *, enabled: bool = True) -> None:
        self.enabled = enabled
        self.degraded = False
        self.saturated = False
        self.started: int | None = None
        self.phase_started: int | None = None
        self.phase: Phase | None = None
        self.samples = tuple(PhaseSample(phase) for phase in PHASES)
        self.continuation = continuation
        self.prepared_us: int | None = None
        self.entry_work_window_us: int | None = None
        self.completed_units = 0
        self.attempted_rank: Literal[0, 1, 2, 3, 4] | None = None
        self.attempted_stage: Stage = "none"
        self.work_stop: Stop = "not_reached"
        self.terminal_stop: Stop = "not_reached"
        self.before: str | None = None
        self.after: str | None = None
        self.response_id: str | None = None
        self.start()

    @diagnostic
    def start(self) -> None:
        self.started = time.monotonic_ns()

    def bounded(
        self, value: int, maximum: int = MAX_US, *, signed: bool = False
    ) -> int:
        lower = -maximum if signed else 0
        if value < lower or value > maximum:
            self.saturated = True
        return min(maximum, max(lower, value))

    @diagnostic
    def begin(self, phase: Phase) -> None:
        self.phase = phase
        self.phase_started = time.monotonic_ns()
        self.samples[PHASES.index(phase)].status = "interrupted"

    @diagnostic
    def end(self, completed: bool) -> None:
        if self.phase is not None and self.phase_started is not None:
            sample = self.samples[PHASES.index(self.phase)]
            sample.elapsed_us = self.bounded(
                (time.monotonic_ns() - self.phase_started) // 1000
            )
            sample.status = "completed" if completed else "interrupted"
        self.phase = None
        self.phase_started = None

    @contextmanager
    def during(self, phase: Phase) -> Iterator[None]:
        self.begin(phase)
        completed = False
        try:
            yield
            completed = True
        finally:
            self.end(completed)

    @diagnostic
    def sql_start(self) -> tuple[Phase, int] | None:
        return (self.phase, time.monotonic_ns()) if self.phase is not None else None

    @diagnostic
    def sql_end(self, kind: SqlKind, started: tuple[Phase, int] | None) -> None:
        if started is not None:
            phase, stamp = started
            sample: SqlSample = getattr(self.samples[PHASES.index(phase)], kind)
            sample.count = self.bounded(sample.count + 1, MAX_COUNT)
            sample.elapsed_us = self.bounded(
                sample.elapsed_us + max(0, (time.monotonic_ns() - stamp) // 1000)
            )

    @diagnostic
    def prepared(self, seconds: float) -> None:
        self.prepared_us = self.bounded(int(seconds * 1_000_000))

    @diagnostic
    def work_entry(self, end: float) -> None:
        self.entry_work_window_us = self.bounded(
            int((end - time.monotonic()) * 1_000_000), signed=True
        )

    @diagnostic
    def attempt(self, rank: int | None, stage: str) -> None:
        if rank not in (None, 0, 1, 2, 3, 4) or stage not in STAGES:
            raise ProjectionUnavailable
        self.attempted_rank = next(
            (item for item in (0, 1, 2, 3, 4) if item == rank), None
        )
        self.attempted_stage = STAGES[STAGES.index(stage)]

    @diagnostic
    def stop(self, stop: Stop) -> None:
        self.work_stop = stop

    @diagnostic
    def checkpoint(self, state: ChangesState, *, initial: bool = False) -> None:
        # Clear first: failure must never retain a stale digest as equality evidence.
        if not initial:
            self.completed_units = self.bounded(self.completed_units + 1, MAX_COUNT)
        self.after = None
        if initial:
            self.before = None
        digest = LogicalProjection().state(state)
        self.after = digest
        if initial:
            self.before = digest

    @diagnostic
    def interrupted(self, state: ChangesState) -> None:
        if (
            state.active is not None
            and state.verification is not None
            and self.attempted_stage
            in (
                "members",
                "claims",
                "histories",
                "native_hash",
                "native_compare",
                "selected",
            )
        ):
            self.attempt(state.active.rank, state.verification.stage)

    @diagnostic
    def response(self, request_id: str) -> None:
        self.response_id = request_id

    @diagnostic
    def failure(self, stop: Stop) -> None:
        self.terminal_stop = stop

    def validate(self) -> None:
        stops = (
            "not_reached",
            "pre_work_yield",
            "unit_check_yield",
            "sql_yield",
            "unchanged_unit",
            "resource_pause",
            "admission_pause",
            "row_budget",
            "limit",
            "library_empty",
            "no_authorized_events",
            "window_exhausted",
            "eof",
            "essential_failure",
            "coherence_refusal",
            "authorization_refusal",
            "invalid_request",
            "upstream_failure",
            "cancelled",
        )
        if self.work_stop not in stops or self.terminal_stop not in stops:
            raise ProjectionUnavailable
        if (
            self.attempted_rank is not None
            and (
                type(self.attempted_rank) is not int
                or self.attempted_rank not in (0, 1, 2, 3, 4)
            )
        ) or self.attempted_stage not in STAGES:
            raise ProjectionUnavailable
        if type(self.saturated) is not bool:
            raise ProjectionUnavailable
        if type(self.continuation) is not bool or len(self.samples) != len(PHASES):
            raise ProjectionUnavailable
        for value in (self.before, self.after):
            if value is not None and (
                type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None
            ):
                raise ProjectionUnavailable

        def integer(value: object, maximum: int = MAX_US, minimum: int = 0) -> None:
            if type(value) is not int or not minimum <= value <= maximum:
                raise ProjectionUnavailable

        integer(self.completed_units, MAX_COUNT)
        if self.prepared_us is not None:
            integer(self.prepared_us)
        if self.entry_work_window_us is not None:
            integer(self.entry_work_window_us, minimum=-MAX_US)
        for phase, sample in zip(PHASES, self.samples, strict=True):
            if sample.phase != phase or sample.status not in (
                "not_started",
                "completed",
                "interrupted",
            ):
                raise ProjectionUnavailable
            integer(sample.elapsed_us)
            for sample_sql in (
                sample.application_sql,
                sample.transaction_sql,
                sample.timeout_set_sql,
                sample.timeout_read_sql,
            ):
                integer(sample_sql.count, MAX_COUNT)
                integer(sample_sql.elapsed_us)

    def serialize(self, outcome: Outcome, service_id: str) -> str:
        self.validate()
        if outcome not in ("returned", "exception", "cancelled"):
            raise ProjectionUnavailable
        correlation: Correlation | None = None
        prefix = (
            "wiki-catalog:"
            if outcome == "returned"
            else "knowledge-workspace:catalog-changes:"
        )
        identity = self.response_id if outcome == "returned" else service_id
        if (
            type(identity) is str
            and len(identity) <= 96
            and re.fullmatch(
                re.escape(prefix)
                + r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                identity,
            )
        ):
            correlation = {
                "kind": "response_request_id"
                if outcome == "returned"
                else "service_request_id",
                "value": identity,
            }

        def sql(sample: SqlSample) -> SqlRecord:
            return {"count": sample.count, "elapsed_us": sample.elapsed_us}

        payload: RecentChangesTrace = {
            "schema": "recent_changes_trace.v1",
            "correlation": correlation,
            "continuation": self.continuation,
            "outcome": outcome,
            "observer_status": "degraded" if self.degraded else "complete",
            "total_us": self.bounded((time.monotonic_ns() - self.started) // 1000)
            if self.started is not None
            else 0,
            "prepared_us": self.prepared_us,
            "entry_work_window_us": self.entry_work_window_us,
            "completed_units": self.completed_units,
            "attempted_rank": self.attempted_rank,
            "attempted_stage": self.attempted_stage,
            "work_stop": self.work_stop,
            "terminal_stop": self.work_stop
            if outcome == "returned"
            else self.terminal_stop,
            "progress": {
                "before": self.before,
                "after": self.after,
                "changed": self.before != self.after
                if self.before is not None and self.after is not None
                else None,
            },
            "phases": [
                {
                    "phase": sample.phase,
                    "status": sample.status,
                    "elapsed_us": sample.elapsed_us,
                    "application_sql": sql(sample.application_sql),
                    "transaction_sql": sql(sample.transaction_sql),
                    "timeout_set_sql": sql(sample.timeout_set_sql),
                    "timeout_read_sql": sql(sample.timeout_read_sql),
                }
                for sample in self.samples
            ],
            "saturated": self.saturated,
        }
        encoded = json.dumps(
            payload, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        )
        if len(encoded.encode("ascii")) > 8192:
            raise ProjectionUnavailable
        return encoded

    @diagnostic
    def emit(self, outcome: Outcome, service_id: str) -> None:
        try:
            encoded = self.serialize(outcome, service_id)
        except Exception:  # noqa: BLE001 - bounded serializer failure becomes unavailable evidence
            self.degraded = True
            # Fixed degraded record, same schema, no potentially malformed values.
            fallback: RecentChangesTrace = {
                "schema": "recent_changes_trace.v1",
                "correlation": None,
                "continuation": bool(self.continuation),
                "outcome": outcome,
                "observer_status": "degraded",
                "total_us": 0,
                "prepared_us": None,
                "entry_work_window_us": None,
                "completed_units": 0,
                "attempted_rank": None,
                "attempted_stage": "none",
                "work_stop": "not_reached",
                "terminal_stop": "not_reached",
                "progress": {"before": None, "after": None, "changed": None},
                "phases": [
                    {
                        "phase": phase,
                        "status": "not_started",
                        "elapsed_us": 0,
                        "application_sql": {"count": 0, "elapsed_us": 0},
                        "transaction_sql": {"count": 0, "elapsed_us": 0},
                        "timeout_set_sql": {"count": 0, "elapsed_us": 0},
                        "timeout_read_sql": {"count": 0, "elapsed_us": 0},
                    }
                    for phase in PHASES
                ],
                "saturated": False,
            }
            encoded = json.dumps(
                fallback, separators=(",", ":"), ensure_ascii=True, allow_nan=False
            )

        def write() -> None:
            with organization_scope():
                logger.info("recent_changes_trace.v1 %s", encoded)

        contextvars.copy_context().run(write)


_current: contextvars.ContextVar[ChangesTrace | None] = contextvars.ContextVar(
    "recent_changes_trace", default=None
)


def current_trace() -> ChangesTrace | None:
    return _current.get()


@contextmanager
def trace_sql(kind: SqlKind) -> Iterator[None]:
    observer = current_trace()
    started = observer.sql_start() if observer is not None else None
    try:
        yield
    finally:
        if observer is not None:
            observer.sql_end(kind, started)


def attempt(rank: int | None, stage: str) -> None:
    observer = current_trace()
    if observer is not None:
        observer.attempt(rank, stage)


@contextmanager
def request_trace(continuation: bool, service_id: str) -> Iterator[ChangesTrace]:
    observer = ChangesTrace(continuation)
    token = _current.set(observer)
    outcome: Outcome = "exception"
    try:
        yield observer
        outcome = "returned"
    except BaseException as exc:
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
            outcome = "cancelled"
            observer.failure("cancelled")
        raise
    finally:
        _current.reset(token)
        observer.emit(outcome, service_id)
