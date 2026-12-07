"""The calibration-sequence resolver port.

``trainer.ingestion`` writes a ``ContentEdit`` per decided comparison, and can optionally
associate it with a connector’s calibration sequence. Without a connector the
trainer learns from the assigned member’s edit in its workspace.

Registration is one slot, idempotent, and returns an unregister function that
only clears the slot if it still holds the resolver it registered.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

#: ``(organization) -> sequence id (str/UUID) or None``.
CalibrationSequenceResolver = Callable[..., Optional[Any]]

_resolver: CalibrationSequenceResolver | None = None


def register_calibration_sequence_resolver(
    resolver: CalibrationSequenceResolver,
) -> Callable[[], None]:
    """Install the resolver that names an organization's calibration sequence."""

    global _resolver
    if not callable(resolver):
        raise TypeError("resolver must be callable")
    _resolver = resolver

    def unregister() -> None:
        global _resolver
        if _resolver is resolver:
            _resolver = None

    return unregister


def calibration_sequence_resolver_available() -> bool:
    return _resolver is not None


def resolve_calibration_sequence_id(*, organization) -> str | None:
    """The calibration sequence id for ``organization``, or ``None``.

    An absent sequence leaves the edit scoped to its workspace member. Errors from
    a configured connector propagate to the caller.
    """

    resolver = _resolver
    if resolver is None:
        return None
    resolved = resolver(organization)
    if resolved is None:
        return None
    return str(getattr(resolved, "id", resolved))
