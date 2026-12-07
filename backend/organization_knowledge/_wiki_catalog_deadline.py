"""Cumulative PostgreSQL work deadlines for the recent-changes request only."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Protocol

from django.db import DatabaseError, connections, transaction
from tenancy.connection_manager import current_tenant_db_alias

from ._wiki_changes_trace import current_trace, trace_sql


class ChangesDeadlineExceeded(TimeoutError):
    """An essential request operation could not finish; no successful page exists."""


class ChangesWorkYield(TimeoutError):
    """Roll back the current work unit, then close and checkpoint completed work."""


class Execute(Protocol):
    def __call__(
        self, sql: str, params: object, many: bool, context: dict[str, object]
    ) -> object: ...


def timeout_milliseconds(value: str) -> int:
    match = re.fullmatch(r"(\d+)\s*(ms|s|min|h|d)?", value)
    if match is None:
        raise ChangesDeadlineExceeded("Unrecognized database statement timeout")
    return (
        int(match[1])
        * {None: 1, "ms": 1, "s": 1000, "min": 60000, "h": 3600000, "d": 86400000}[
            match[2]
        ]
    )


@dataclass
class ChangesDeadline:
    alias: str
    end: float
    prior_ms: int
    work_end: float | None = None
    expired: ChangesDeadlineExceeded | None = None

    def record_expiry(self, message: str) -> ChangesDeadlineExceeded:
        observer = current_trace()
        if observer is not None:
            observer.failure("essential_failure")
        if self.expired is None:
            self.expired = ChangesDeadlineExceeded(message)
        return self.expired

    def check(self) -> None:
        if self.expired is not None:
            raise self.expired
        if time.monotonic() >= self.end:
            raise self.record_expiry("Recent changes request deadline exceeded")
        if self.work_end is not None and time.monotonic() >= self.work_end:
            observer = current_trace()
            if observer is not None:
                observer.stop("unit_check_yield")
            raise ChangesWorkYield("Recent changes work window exhausted")

    @contextmanager
    def work(self, end: float) -> Iterator[None]:
        previous = self.work_end
        self.work_end = min(end, self.end)
        try:
            try:
                self.check()
            except ChangesWorkYield:
                observer = current_trace()
                if observer is not None:
                    observer.stop("pre_work_yield")
                raise
            yield
        finally:
            self.work_end = previous

    def execute(
        self,
        execute: Execute,
        sql: str,
        params: object,
        many: bool,
        context: dict[str, object],
    ) -> object:
        # Recovery must run after a cancelled statement, without issuing a SET in
        # an aborted savepoint. These are Django's transaction-control statements.
        if re.fullmatch(
            r'(?:SAVEPOINT|RELEASE SAVEPOINT|ROLLBACK TO SAVEPOINT) "[^";]+"', sql
        ):
            with trace_sql("transaction_sql"):
                return execute(sql, params, many, context)
        self.check()
        end = min(self.end, self.work_end) if self.work_end is not None else self.end
        remaining_ms = max(1, math.ceil((end - time.monotonic()) * 1000))
        own_limit = self.prior_ms == 0 or remaining_ms <= self.prior_ms
        effective = remaining_ms if own_limit else self.prior_ms
        with trace_sql("timeout_set_sql"):
            execute(
                "SELECT set_config('statement_timeout', %s, true)",
                [str(effective)],
                False,
                context,
            )
        try:
            with trace_sql("application_sql"):
                return execute(sql, params, many, context)
        except DatabaseError as exc:
            cause = exc.__cause__
            code = getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)
            message = getattr(getattr(cause, "diag", None), "message_primary", "")
            if (
                own_limit
                and code == "57014"
                and "statement timeout" in message
                and time.monotonic() >= end
            ):
                if self.work_end is not None and self.work_end < self.end:
                    observer = current_trace()
                    if observer is not None:
                        observer.stop("sql_yield")
                    raise ChangesWorkYield(
                        "Recent changes SQL work window exhausted"
                    ) from exc
                raise self.record_expiry(
                    "Recent changes SQL deadline exceeded"
                ) from exc
            raise


@contextmanager
def changes_deadline(seconds: float) -> Iterator[ChangesDeadline]:
    started = time.monotonic()
    alias = current_tenant_db_alias()
    connection = connections[alias]
    if connection.vendor != "postgresql":
        raise ChangesDeadlineExceeded(
            "Recent changes requires PostgreSQL deadline enforcement"
        )
    # Own a savepoint even for an already-bound caller. On error, transaction-local
    # GUCs roll back with this unit; no restoration SQL runs in an aborted unit.
    deadline: ChangesDeadline | None = None
    try:
        with transaction.atomic(using=alias):
            with connection.cursor() as cursor:
                with trace_sql("timeout_read_sql"):
                    cursor.execute("SELECT current_setting('statement_timeout')")
                previous = cursor.fetchone()[0]
            deadline = ChangesDeadline(
                alias, started + seconds, timeout_milliseconds(previous)
            )
            with connection.execute_wrapper(deadline.execute):
                deadline.check()
                yield deadline
                deadline.check()
            with connection.cursor() as cursor, trace_sql("timeout_set_sql"):
                cursor.execute(
                    "SELECT set_config('statement_timeout', %s, true)", [previous]
                )
            deadline.check()
    except Exception:
        # A binder can replace our timeout with its own refusal. Recover only
        # this request's recorded expiry, after the enclosing unit rolled back.
        if deadline is not None and deadline.expired is not None:
            raise deadline.expired
        raise
