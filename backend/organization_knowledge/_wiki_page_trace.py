"""Closed, best-effort phase observation for an explicitly correlated page read.

No database work or product decisions belong here. Authentication, middleware,
DRF's final rendering and the network are outside this observer's wall time.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
from typing import TYPE_CHECKING, Literal, ParamSpec, TypedDict, TypeVar, cast

from core.otel import current_trace_id
from tenancy.context import organization_scope

if TYPE_CHECKING:
    from rest_framework.request import Request

Phase = Literal[
    "context",
    "request_validation",
    "role",
    "read_leg",
    "identity",
    "open_guard",
    "open_fingerprint",
    "restore",
    "verify",
    "materialize",
    "save",
    "present",
    "links",
    "continuation_save",
    "close",
    "cleanup",
    "serialize",
    "response",
]
PHASES: tuple[Phase, ...] = (
    "context",
    "request_validation",
    "role",
    "read_leg",
    "identity",
    "open_guard",
    "open_fingerprint",
    "restore",
    "verify",
    "materialize",
    "save",
    "present",
    "links",
    "continuation_save",
    "close",
    "cleanup",
    "serialize",
    "response",
)
Status = Literal["not_started", "completed", "interrupted"]
ObserverStatus = Literal["complete", "degraded"]
Outcome = Literal["response", "exception", "cancelled"]
ResultKind = Literal["page", "pending", "none"]
MAX_US = 2**63 - 1
logger = logging.getLogger(__name__)
P = ParamSpec("P")
T = TypeVar("T")


class PhaseRecord(TypedDict):
    phase: Phase
    status: Status
    elapsed_us: int


class PhaseBegin(TypedDict):
    schema: Literal["page_read_trace.v1"]
    event: Literal["phase_begin"]
    trace_id: str
    service_request_id: str | None
    seq: int
    phase: Phase
    elapsed_us: int
    observer_status: ObserverStatus


class Terminal(TypedDict):
    schema: Literal["page_read_trace.v1"]
    event: Literal["terminal"]
    trace_id: str
    service_request_id: str | None
    seq: int
    outcome: Outcome
    http_status: int | None
    result_kind: ResultKind
    total_us: int
    observer_status: ObserverStatus
    phases: list[PhaseRecord]


@dataclass(slots=True)
class PhaseSample:
    phase: Phase
    status: Status = "not_started"
    elapsed_us: int = 0


def diagnostic(method: Callable[P, T]) -> Callable[P, T | None]:
    @wraps(method)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> T | None:
        try:
            return method(*args, **kwargs)
        except Exception:  # noqa: BLE001 - observation must not replace a product outcome
            observer = cast(PageTrace, args[0])
            observer.degraded = True
            return None

    return guarded


class PageTrace:
    def __init__(self, trace_id: str) -> None:
        self.trace_id = trace_id
        self.service_id: str | None = None
        self.started = time.perf_counter_ns()
        self.active_started = self.started
        self.active: PhaseSample | None = None
        self.samples = [PhaseSample(phase) for phase in PHASES]
        self.last_index = -1
        self.seq = 0
        self.degraded = False
        self.http_status: int | None = None
        self.result_kind: ResultKind = "none"

    def elapsed(self, started: int, now: int) -> int:
        if type(now) is not int or type(started) is not int:
            raise ValueError("invalid observation clock")
        value = (now - started) // 1000
        if not 0 <= value <= MAX_US:
            self.degraded = True
        return min(MAX_US, max(0, value))

    def end_phase(self, now: int, interrupted: bool) -> None:
        if self.active is not None:
            self.active.elapsed_us = self.elapsed(self.active_started, now)
            self.active.status = "interrupted" if interrupted else "completed"
            self.active = None

    def status(self) -> ObserverStatus:
        return "degraded" if self.degraded else "complete"

    def emit(self, record: PhaseBegin | Terminal) -> None:
        encoded = json.dumps(record, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
        if len(encoded.encode("ascii")) > (1024 if record["event"] == "phase_begin" else 8192):
            raise ValueError("observation exceeds bound")

        def write() -> None:
            with organization_scope():
                logger.info("page_read_trace.v1 %s", encoded)

        contextvars.copy_context().run(write)

    @diagnostic
    def begin(self, phase: Phase, *, interrupted: bool = False) -> None:
        index = PHASES.index(phase)
        if index <= self.last_index:
            self.degraded = True
            return
        now = time.perf_counter_ns()
        self.end_phase(now, interrupted)
        self.last_index = index
        self.active = self.samples[index]
        self.active.status = "interrupted"  # A begin alone never proves completion.
        self.active_started = now
        self.seq += 1
        elapsed = self.elapsed(self.started, now)
        self.emit(
            {
                "schema": "page_read_trace.v1",
                "event": "phase_begin",
                "trace_id": self.trace_id,
                "service_request_id": self.service_id,
                "seq": self.seq,
                "phase": phase,
                "elapsed_us": elapsed,
                "observer_status": self.status(),
            }
        )

    @diagnostic
    def attach(self, service_id: str) -> None:
        if (
            not isinstance(service_id, str)
            or re.fullmatch(
                r"knowledge-workspace:catalog-pages:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                service_id,
            )
            is None
            or self.service_id not in (None, service_id)
        ):
            self.degraded = True
            return
        self.service_id = service_id

    @diagnostic
    def responded(self, status: int, kind: ResultKind) -> None:
        if (
            type(status) is not int
            or not 100 <= status <= 599
            or kind not in ("none", "page", "pending")
            or (kind != "none" and status != 200)
        ):
            self.degraded = True
            return
        self.http_status, self.result_kind = status, kind

    @diagnostic
    def finish(self, escaped: BaseException | None) -> None:
        outcome: Outcome = (
            "response" if self.http_status is not None and escaped is None else "exception"
        )
        if isinstance(escaped, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
            outcome = "cancelled"
        now = time.perf_counter_ns()
        self.end_phase(now, outcome != "response")
        self.seq += 1
        elapsed = self.elapsed(self.started, now)
        self.emit(
            {
                "schema": "page_read_trace.v1",
                "event": "terminal",
                "trace_id": self.trace_id,
                "service_request_id": self.service_id,
                "seq": self.seq,
                "outcome": outcome,
                "http_status": self.http_status if outcome == "response" else None,
                "result_kind": self.result_kind if outcome == "response" else "none",
                "total_us": elapsed,
                "observer_status": self.status(),
                "phases": [
                    {
                        "phase": sample.phase,
                        "status": sample.status,
                        "elapsed_us": sample.elapsed_us,
                    }
                    for sample in self.samples
                ],
            }
        )


_current: contextvars.ContextVar[PageTrace | None] = contextvars.ContextVar(
    "page_read_trace", default=None
)


def current_observer() -> PageTrace | None:
    return _current.get()


def begin(phase: Phase, *, interrupted: bool = False) -> None:
    observer = current_observer()
    if observer is not None:
        observer.begin(phase, interrupted=interrupted)


def attach(service_id: str) -> None:
    observer = current_observer()
    if observer is not None:
        observer.attach(service_id)


def responded(status: int, kind: ResultKind = "none") -> None:
    observer = current_observer()
    if observer is not None:
        observer.responded(status, kind)


@contextmanager
def http_observer(request: Request, operation: str) -> Iterator[None]:
    observer = None
    try:
        if operation == "pages" and request.query_params.get("op") == "read":
            incoming = request.headers.get("traceparent", "")
            match = re.fullmatch(r"00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}", incoming)
            if match is not None and match[1] != "0" * 32 and match[2] != "0" * 16:
                active = current_trace_id()
                if active == match[1]:
                    observer = PageTrace(active)
    except Exception:  # noqa: BLE001 - construction/decoding is diagnostic only
        observer = None
    token = _current.set(observer)
    escaped = None
    try:
        yield
    except BaseException as exc:
        escaped = exc
        raise
    finally:
        try:
            if observer is not None:
                observer.finish(escaped)
        finally:
            _current.reset(token)
