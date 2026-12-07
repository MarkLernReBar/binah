"""Declared ops events: the machine-readable operational lines this app emits.

WHAT AN OPS EVENT IS, AND WHY THE DECLARATION COMES FIRST
--------------------------------------------------------

An ops event is not a log message with a nicer format. It is a NAMED, DECLARED
fact with a closed set of outcomes, a closed set of attribute fields, an owner,
and a severity -- because something outside the process pages on it. Keeping the
declaration in code rather than in prose is what makes four failure modes
impossible instead of merely discouraged:

* an UNDECLARED event name (a typo, or a renamed event still emitted under the
  old name) -- refused at emit time, and caught at import time in strict mode;
* an UNDECLARED outcome -- an outcome string invented at a call site is how a
  paging rule silently stops matching;
* an UNDECLARED attribute -- the free-form keys are exactly where tenant data
  would leak into an operational line, so the field set is closed and every value
  is capped and scrubbed;
* a DUPLICATE declaration -- two events with one name and different meaning,
  where one app silently overwrites the other's contract.

So this module is the register, and :func:`emit_ops_event` is the only writer.

WHAT THIS BUILD DOES NOT HAVE, AND WHY THAT IS NOT A GAP HERE
-------------------------------------------------------------

The source tree routes these lines into a cell-wide collector through a
``core.ops_events`` census and AWS CloudWatch sinks (``task_outbox.observability``
keeps the sink allowlist). Binah ships the DECLARATION and the canonical LINE --
one JSON object per event on the ``binah.ops`` logger, with the level taken from
the declaration -- and leaves the destination to deployment logging, which is
where the source's own sink also ends up. A collector reads
``event.name``/``event.outcome`` and pages; nothing here needs to know where the
line lands.

``emit_ops_event`` NEVER RAISES uncaught, for the reason the source records: an
operational line is a report about work, and a failed report must not fail the
work it describes. In ``ops_events_strict()`` mode it raises instead, which is
how tests and the import-time checks catch a bad declaration.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional

from tenancy.context import get_current_organization_id

__all__ = [
    "OpsEvent",
    "OpsEventDefinitionError",
    "OpsEventError",
    "StateCheck",
    "all_events",
    "all_state_checks",
    "emit_ops_event",
    "get_event",
    "ops_events_strict",
    "register_event",
    "register_state_check",
]

logger = logging.getLogger("binah.ops")

#: Event and attribute names: dotted lowercase slugs, so a name is a stable
#: identifier rather than a sentence.
EVENT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
SLUG_RE = re.compile(r"^[a-z][a-z0-9_]*$")

AUDIENCES = ("record", "attention", "page")
SEVERITIES = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
DEFAULT_PROVIDER = "binah"
OTHER = "other"

#: A declaration cap, not a design target: it is how a runaway loop of
#: one-event-per-value is caught in review rather than in the collector's bill.
MAX_OUTCOMES_PER_EVENT = 64
MAX_FIELDS_PER_EVENT = 24

#: Attribute names the emitter owns. A declaration that tries to use one would
#: produce a line with two meanings for one key.
RESERVED_FIELDS = frozenset(
    {
        "event",
        "owner",
        "outcome",
        "severity",
        "timestamp",
        "organization_id",
        "provider",
        "gauge",
        "error",
        "service",
        "version",
    }
)

#: A value longer than this is truncated in the line. Operational attributes are
#: identifiers and counts; a long value is either a mistake or a payload.
MAX_ATTRIBUTE_LENGTH = 200

_API_VERSION = 1


class OpsEventDefinitionError(ValueError):
    """An ``OpsEvent`` or ``StateCheck`` declaration is invalid."""


class OpsEventError(Exception):
    """An emission violated its declaration (unknown event, outcome, or field)."""


@dataclass(frozen=True)
class OpsEvent:
    """One declared ops event. ``name`` is a literal; variable parts go in ``outcome``."""

    name: str
    owner: str
    description: str
    outcomes: tuple[str, ...]
    audience: str = "record"
    severity: str = "INFO"
    providers: tuple[str, ...] = (DEFAULT_PROVIDER,)
    fields: tuple[str, ...] = ()
    gauges: tuple[str, ...] = ()
    requires_org: bool = False
    feeds_ratio: bool = False
    sample_rate: float = 1.0
    runbook: str = ""
    version: int = 1

    @property
    def needs_runbook(self) -> bool:
        return self.audience == "page" or self.feeds_ratio


@dataclass(frozen=True)
class StateCheck:
    """A census check: how a gauge for one event is produced when asked.

    Declared here so the check, its owner and its event live beside the event
    they measure. ``run`` returns the current value; an owner that has no census
    runner in its deployment declares ``run=None`` and the collector's own query
    fills the gauge.
    """

    name: str
    owner: str
    description: str
    event: str
    run: Optional[Callable[..., int]] = field(default=None, compare=False)
    unit: str = "Count"


_events: dict[str, OpsEvent] = {}
_state_checks: dict[str, StateCheck] = {}
_lock = threading.Lock()


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise OpsEventDefinitionError(message)


def _check_slugs(event: OpsEvent, label: str, values: tuple[str, ...]) -> None:
    _require(isinstance(values, tuple), f"{event.name}: {label} must be a tuple")
    _require(len(set(values)) == len(values), f"{event.name}: duplicate {label}")
    for value in values:
        _require(
            isinstance(value, str) and bool(SLUG_RE.match(value)),
            f"{event.name}: {label} value {value!r} is not a lowercase slug",
        )


def validate_event(event: OpsEvent) -> None:
    """Raise :class:`OpsEventDefinitionError` for any invalid declaration."""

    _require(isinstance(event, OpsEvent), "register_event takes an OpsEvent")
    _require(bool(EVENT_NAME_RE.match(event.name or "")), f"bad event name {event.name!r}")
    _require(bool(str(event.owner).strip()), f"{event.name}: owner is required")
    _require(bool(str(event.description).strip()), f"{event.name}: description is required")
    _require(event.audience in AUDIENCES, f"{event.name}: audience must be one of {AUDIENCES}")
    _require(event.severity in SEVERITIES, f"{event.name}: unknown severity {event.severity!r}")
    _check_slugs(event, "outcomes", event.outcomes)
    _require(bool(event.outcomes), f"{event.name}: declare at least one outcome")
    _require(
        len(event.outcomes) <= MAX_OUTCOMES_PER_EVENT,
        f"{event.name}: more than {MAX_OUTCOMES_PER_EVENT} outcomes",
    )
    _require(OTHER not in event.outcomes, f"{event.name}: {OTHER!r} is reserved")
    _check_slugs(event, "providers", event.providers)
    _require(bool(event.providers), f"{event.name}: declare at least one provider")
    _require(OTHER not in event.providers, f"{event.name}: {OTHER!r} is reserved")
    _check_slugs(event, "fields", event.fields)
    _require(len(event.fields) <= MAX_FIELDS_PER_EVENT, f"{event.name}: too many fields")
    _require(
        not RESERVED_FIELDS.intersection(event.fields),
        f"{event.name}: fields may not use reserved names {sorted(RESERVED_FIELDS)}",
    )
    _check_slugs(event, "gauges", event.gauges)
    _require(0.0 < float(event.sample_rate) <= 1.0, f"{event.name}: sample_rate in (0, 1]")
    _require(
        not (event.feeds_ratio and event.sample_rate != 1.0),
        f"{event.name}: a ratio event is never sampled",
    )
    _require(
        not (event.audience == "page" and event.sample_rate != 1.0),
        f"{event.name}: a page event is never sampled",
    )
    _require(int(event.version) >= 1, f"{event.name}: version must be >= 1")
    # A page or ratio event must NAME the runbook a responder reads. Binah keeps
    # the path (a deployment document, not this package's file) rather than
    # stat-ing it, because the runbooks ship with the production logging and
    # paging configuration -- a missing file here would fail every app import.
    if event.needs_runbook:
        _require(bool(str(event.runbook).strip()), f"{event.name}: page and ratio events need a runbook path")


def register_event(event: OpsEvent) -> OpsEvent:
    """Declare ``event``. Re-registering an identical declaration is a no-op."""

    validate_event(event)
    with _lock:
        existing = _events.get(event.name)
        if existing is not None and existing != event:
            raise OpsEventDefinitionError(f"{event.name}: declared twice, differently")
        _events[event.name] = event
    return event


def register_state_check(check: StateCheck) -> StateCheck:
    _require(isinstance(check, StateCheck), "register_state_check takes a StateCheck")
    _require(bool(SLUG_RE.match(check.name or "")), f"bad state check name {check.name!r}")
    _require(bool(str(check.owner).strip()), f"{check.name}: owner is required")
    _require(check.event in _events, f"{check.name}: event {check.event!r} is not declared")
    with _lock:
        existing = _state_checks.get(check.name)
        if existing is not None and existing != check:
            raise OpsEventDefinitionError(f"{check.name}: declared twice, differently")
        _state_checks[check.name] = check
    return check


def get_event(name: str) -> Optional[OpsEvent]:
    return _events.get(name)


def all_events() -> tuple[OpsEvent, ...]:
    with _lock:
        return tuple(sorted(_events.values(), key=lambda event: event.name))


def all_state_checks() -> tuple[StateCheck, ...]:
    with _lock:
        return tuple(sorted(_state_checks.values(), key=lambda check: check.name))


def ops_events_strict() -> bool:
    """The one reader of ``OPS_EVENTS_STRICT``. Never raises; False when unknown.

    Strict mode turns "this emission violates its declaration" from a warning
    into an exception, which is what a test or an import-time check wants. It is
    read from settings rather than kept in process state so an
    ``override_settings(OPS_EVENTS_STRICT=True)`` covers every call site in the
    block, including ones reached through another module.
    """

    try:
        from django.conf import settings

        return bool(getattr(settings, "OPS_EVENTS_STRICT", False))
    except Exception:  # noqa: BLE001 - settings not configured yet
        return False


def _clean(value: Any) -> Any:
    """Cap and shape one attribute value so a line can never carry a payload."""

    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = str(value)
    return text[:MAX_ATTRIBUTE_LENGTH]


def _prepare(
    name: str,
    *,
    outcome: str,
    organization_id: object,
    gauge: Optional[Mapping[str, Any]],
    error: Optional[BaseException],
    raw_attrs: Mapping[str, Any],
) -> dict[str, Any]:
    event = _events.get(str(name))
    if event is None:
        raise OpsEventError(f"undeclared ops event {name!r}")
    if not isinstance(outcome, str) or not SLUG_RE.match(outcome):
        raise OpsEventError(f"{event.name}: outcome must be a lowercase slug")
    if outcome not in event.outcomes:
        raise OpsEventError(f"{event.name}: undeclared outcome {outcome!r}")
    if event.requires_org and not organization_id:
        raise OpsEventError(f"{event.name}: an organization is required for this event")

    attrs: dict[str, Any] = {}
    for key, value in raw_attrs.items():
        if key == "provider":
            if str(value) not in event.providers:
                raise OpsEventError(f"{event.name}: undeclared provider {value!r}")
            attrs["provider"] = str(value)
            continue
        if key not in event.fields:
            raise OpsEventError(f"{event.name}: undeclared attribute {key!r}")
        attrs[key] = _clean(value)

    line: dict[str, Any] = {
        "api_version": _API_VERSION,
        "event": event.name,
        "owner": event.owner,
        "outcome": outcome,
        "severity": event.severity,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "service": event.providers[0],
    }
    if organization_id:
        line["organization_id"] = str(organization_id)
    if gauge is not None:
        gauge_name = str(gauge.get("name") or "")
        if gauge_name not in event.gauges:
            raise OpsEventError(f"{event.name}: undeclared gauge {gauge_name!r}")
        line["gauge"] = {
            "name": gauge_name,
            "value": gauge.get("value"),
            "unit": str(gauge.get("unit") or "Count"),
        }
    if error is not None:
        line["error"] = {
            "type": type(error).__name__,
            "message": _clean(error)[:MAX_ATTRIBUTE_LENGTH],
        }
    if attrs:
        line["attrs"] = attrs
    return line


def emit_ops_event(
    name: str,
    *,
    outcome: str,
    organization: Any = None,
    organization_id: Any = None,
    gauge: Optional[Mapping[str, Any]] = None,
    error: Optional[BaseException] = None,
    **attrs: Any,
) -> bool:
    """Write one ops event line. Returns whether the line was written.

    ``name`` must be a literal declared by some ``ops_events`` module, and
    ``attrs`` must be that event's declared ``fields`` (plus ``provider``). An
    error, or any exception at all, is reported on the ``binah.ops`` logger and
    NEVER raised into the caller -- except in strict mode, where the caller is a
    test or an import-time check and the raise is the point.
    """

    strict_mode = ops_events_strict()
    try:
        resolved_organization_id = (
            organization_id
            if organization_id
            else getattr(organization, "id", None) or get_current_organization_id()
        )
        line = _prepare(
            name,
            outcome=outcome,
            organization_id=resolved_organization_id,
            gauge=gauge,
            error=error,
            raw_attrs=attrs,
        )
        logger.log(
            logging.getLevelName(line["severity"]),
            json.dumps(line, sort_keys=True, default=str),
        )
        return True
    except OpsEventError:
        if strict_mode:
            raise
        logger.warning("ops event refused: %s", name, exc_info=True)
        return False
    except Exception:  # noqa: BLE001 - a report must never fail the work it describes
        if strict_mode:
            raise
        logger.warning("ops event emission failed: %s", name, exc_info=True)
        return False
