"""The current trace id, for log correlation and for the page-read observer.

ONE QUESTION, TWO SOURCES, IN THAT ORDER
----------------------------------------

:func:`current_trace_id` answers "which trace is this work part of". It reads:

1. the active OpenTelemetry span, when the ``opentelemetry`` package is
   installed AND a provider has been configured. Binah declares no
   ``opentelemetry`` dependency and configures no provider, so in this build
   that leg answers nothing -- but it is the leg that becomes live the day the
   package is added, with no change here.
2. the ambient trace context bound by :func:`bind_trace_id`, which is what the
   request path fills from an incoming W3C ``traceparent`` header.

Leg 2 is why this module is not a placeholder. ``organization_knowledge``'s
page-read observer opens ONLY when the incoming ``traceparent`` trace id equals
``current_trace_id()`` -- it is a diagnostic that a caller opts into by sending
a header, and it must refuse to attach to a trace id that does not match the
work. With leg 2 the header a caller sends IS the trace id of the work, so the
observer correlates with the caller's trace instead of never firing. With leg 1
alone it would never fire, and the observer would be dead code in this build.

``tenancy.middleware`` performs the bind, because it is the one place every
request already passes through and it owns nothing else about the trace.

IMPORT SAFETY IS A HARD REQUIREMENT. ``opentelemetry`` is optional and may be
absent. Every import of it is function-local and guarded, so importing this
module never fails and the accessors never raise -- they degrade to ``""`` /
``None``.
"""

from __future__ import annotations

import contextvars
import re

from contextlib import contextmanager
from typing import Iterator, Optional

#: W3C ``traceparent``: ``version-traceid-spanid-flags``. Matched in full so a
#: malformed or truncated header binds nothing rather than binding a guess.
TRACEPARENT_PATTERN = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")

#: An all-zero trace id is the W3C "no trace" sentinel and is never bound.
_ZERO_TRACE_ID = "0" * 32

_TRACE_ID: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "otel_trace_id", default=None
)
_SPAN_ID: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "otel_span_id", default=None
)


def _normalized_trace_id(value: object) -> Optional[str]:
    """A 32-hex lowercase trace id, or ``None`` for anything that is not one."""

    token = str(value or "").strip().lower()
    if len(token) != 32 or token == _ZERO_TRACE_ID:
        return None
    try:
        int(token, 16)
    except ValueError:
        return None
    return token


def parse_traceparent(header: object) -> Optional[tuple[str, str]]:
    """``(trace_id, span_id)`` from a W3C ``traceparent`` header, or ``None``.

    A version other than ``00``, a truncated value, a non-hex value and the
    all-zero sentinels all answer ``None``: an unusable header binds nothing, and
    the work simply runs without a trace id.
    """

    match = TRACEPARENT_PATTERN.fullmatch(str(header or "").strip().lower())
    if match is None:
        return None
    trace_id = _normalized_trace_id(match.group(1))
    if trace_id is None:
        return None
    if match.group(2) == "0" * 16:
        return None
    return trace_id, match.group(2)


@contextmanager
def bind_trace_id(trace_id: object, *, span_id: object = None) -> Iterator[Optional[str]]:
    """Bind the ambient trace id for the block, then restore what was there.

    Restoring rather than clearing matters for the same reason it does for the
    organization scope: a nested observer must not destroy an enclosing one's
    trace id for the rest of the request.
    """

    normalized = _normalized_trace_id(trace_id)
    if normalized is None:
        yield None
        return
    normalized_span = str(span_id or "").strip().lower() or None
    trace_token = _TRACE_ID.set(normalized)
    span_token = _SPAN_ID.set(normalized_span)
    try:
        yield normalized
    finally:
        _TRACE_ID.reset(trace_token)
        _SPAN_ID.reset(span_token)


def _span_trace_id() -> Optional[str]:
    """The active OpenTelemetry span's trace id, or ``None``.

    Guarded on the whole read: the package may be absent, and no provider may be
    configured. Either way this answers ``None`` rather than raising.
    """

    try:
        from opentelemetry import trace

        context = trace.get_current_span().get_span_context()
        if context is None or not context.is_valid:
            return None
        return _normalized_trace_id(format(context.trace_id, "032x"))
    except Exception:  # noqa: BLE001 - telemetry must never break a request
        return None


def current_trace_id() -> str:
    """The active trace id as 32-hex lowercase, else ``""``.

    Never raises and never returns ``None``: log filters populate a ``trace``
    token from this on every line, and an empty token is the honest answer when
    the work is not part of a trace.
    """

    return _span_trace_id() or _TRACE_ID.get() or ""


def current_traceparent() -> Optional[str]:
    """The W3C ``traceparent`` for the current work, else ``None``.

    Format: ``00-{trace_id:032x}-{span_id:016x}-{trace_flags:02x}``. Returns
    ``None`` when there is no usable trace id so callers omit the header entirely
    rather than emitting the literal ``"None"``.
    """

    try:
        from opentelemetry import trace

        context = trace.get_current_span().get_span_context()
        if context is not None and context.is_valid:
            return "00-{trace_id:032x}-{span_id:016x}-{flags:02x}".format(
                trace_id=context.trace_id,
                span_id=context.span_id,
                flags=int(context.trace_flags),
            )
    except Exception:  # noqa: BLE001 - telemetry must never break a request
        pass
    trace_id = _normalized_trace_id(_TRACE_ID.get())
    span_id = str(_SPAN_ID.get() or "").strip().lower()
    if trace_id is None or len(span_id) != 16:
        return None
    return f"00-{trace_id}-{span_id}-01"
