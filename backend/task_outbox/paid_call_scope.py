"""The paid-call scope of one running stage: a cancel check and an answer memo.

FAULT-3. A stage calls paid providers far below its own code: the Jev client
(``organization_knowledge.judgment``), the retrieval adapter
(``integrations.services.research_retrieval``) and the Agent Summary writer.
Those modules must not import the Research engine. So the engine binds one
scope object for the stage in a context variable, and each paid client asks it
two things before it spends:

* ``cancelled()``: is the stage's run already terminal? Then make no call.
* ``recall(call, fingerprint)`` / ``remember(...)``: was this exact call already
  answered for this child and stage? Then reuse the stored answer.

No scope bound (a test, a shell, a non-Research caller) means: not cancelled,
nothing recalled, nothing remembered. Behaviour is then the same as before.

A fault inside the scope never changes an answer: every helper here catches it
and degrades to "not cancelled" / "not recalled".

Thread pools do not carry context variables. A pool that runs paid calls for a
stage must submit ``carry(fn)``, not ``fn``.
"""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Protocol

logger = logging.getLogger(__name__)


class PaidCallScope(Protocol):
    #: ``time.monotonic()`` value past which the stage must not start a paid call, or ``None``.
    deadline: float | None

    def cancelled(self, *, max_age_seconds: float | None = None) -> str:
        """The run's terminal status, or ``""`` while it is open."""

    def recall(self, call: str, fingerprint: Mapping[str, Any]) -> dict[str, Any] | None: ...

    def remember(self, call: str, fingerprint: Mapping[str, Any], receipt: Mapping[str, Any]) -> None: ...


_SCOPE: contextvars.ContextVar[PaidCallScope | None] = contextvars.ContextVar(
    "paid_call_scope", default=None
)


def current() -> PaidCallScope | None:
    return _SCOPE.get()


@contextmanager
def bound(scope: PaidCallScope | None) -> Iterator[PaidCallScope | None]:
    """Bind ``scope`` for the calls made inside the block (and the threads that ``carry`` it)."""

    token = _SCOPE.set(scope)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


def carry(fn: Callable[..., Any]) -> Callable[..., Any]:
    """``fn`` with the caller's paid-call scope bound: use for every pool ``submit`` of paid work.

    Only this one variable crosses into the pool thread. Every other context
    variable of the pool thread (tenant alias, ambient organization) stays as it
    was, so carrying the scope cannot change database routing.
    """

    scope = _SCOPE.get()
    if scope is None:
        return fn

    def run(*args: Any, **kwargs: Any) -> Any:
        # A fresh copy per call: a Context cannot be entered by two threads at once,
        # and ``pool.map(carry(fn), items)`` runs the same wrapper on several threads.
        def bound_call() -> Any:
            _SCOPE.set(scope)
            return fn(*args, **kwargs)

        return contextvars.copy_context().run(bound_call)

    return run


def cancelled(*, max_age_seconds: float | None = None) -> str:
    """The bound run's terminal status, or ``""`` (open, no scope, or the check failed)."""

    scope = _SCOPE.get()
    if scope is None:
        return ""
    try:
        return str(scope.cancelled(max_age_seconds=max_age_seconds) or "")
    except Exception:  # noqa: BLE001 - a failed check never stops a stage
        logger.warning("paid-call scope: cancel check failed", exc_info=True)
        return ""


def deadline() -> float | None:
    scope = _SCOPE.get()
    value = getattr(scope, "deadline", None) if scope is not None else None
    return float(value) if isinstance(value, (int, float)) else None


def recall(call: str, fingerprint: Mapping[str, Any]) -> dict[str, Any] | None:
    scope = _SCOPE.get()
    if scope is None:
        return None
    try:
        receipt = scope.recall(call, fingerprint)
    except Exception:  # noqa: BLE001 - a memo fault means "ask the provider"
        logger.warning("paid-call scope: memo read failed", extra={"call": call}, exc_info=True)
        return None
    return dict(receipt) if isinstance(receipt, Mapping) else None


def remember(call: str, fingerprint: Mapping[str, Any], receipt: Mapping[str, Any]) -> None:
    scope = _SCOPE.get()
    if scope is None:
        return
    try:
        scope.remember(call, fingerprint, receipt)
    except Exception:  # noqa: BLE001 - a memo fault never changes the answer
        logger.warning("paid-call scope: memo write failed", extra={"call": call}, exc_info=True)
