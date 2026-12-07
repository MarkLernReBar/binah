"""Typed readers for configuration values, with the error type callers expect.

A configuration mistake must say which setting is wrong and what it got, in one
sentence, and it must raise the caller's own error type so a dreaming problem
arrives as ``DreamingConfigError`` and a page-fetch problem as its own.
"""

from __future__ import annotations

from collections.abc import Callable

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off", ""})

ErrorFactory = Callable[[str], BaseException]


class ConfigurationError(ValueError):
    """A deployment setting that cannot be used as given."""


def parse_bool_value(value: object, *, name: str, error: ErrorFactory = ConfigurationError) -> bool:
    text = str(value if value is not None else "").strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise error(f"{name} must be a boolean, got {value!r}")


def parse_int_value(value: object, *, name: str, error: ErrorFactory = ConfigurationError) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise error(f"{name} must be a whole number, got {value!r}") from exc


def parse_float_value(value: object, *, name: str, error: ErrorFactory = ConfigurationError) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise error(f"{name} must be a number, got {value!r}") from exc


__all__ = [
    "ConfigurationError",
    "parse_bool_value",
    "parse_float_value",
    "parse_int_value",
]
