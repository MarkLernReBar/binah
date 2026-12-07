"""Dependency-neutral validation for durable policy reason codes.

A reason code is written into a policy decision, an audit event and an alert and
is then read by an operator, a runbook and an eval digest. It is therefore a
STABLE IDENTIFIER, not prose: lowercase, bounded, and drawn from a closed
grammar, so a code cannot become a free-text channel into a durable record.

Ported from the source tree's ``core/reason_codes.py`` rather than imported: that
module is a pure grammar with no Django import, and ``core`` in this product is a
models-only app. The two functions and the pattern are unchanged, which is what
keeps a decision recorded by this build readable by a report written against the
other.
"""

from __future__ import annotations

import re
from typing import Any

_STABLE_REASON_CODE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,119}$")


def is_stable_reason_code(value: Any) -> bool:
    """Return whether a value is safe for durable policy and audit records."""

    return isinstance(value, str) and bool(_STABLE_REASON_CODE_RE.fullmatch(value.strip()))


def normalize_reason_code(value: Any, *, fallback: str) -> str:
    """Return a normalized stable reason code or a validated stable fallback."""

    normalized_fallback = fallback.strip() if isinstance(fallback, str) else ""
    if not is_stable_reason_code(normalized_fallback):
        raise ValueError("Reason-code fallback must be a stable reason code.")
    normalized_value = value.strip() if isinstance(value, str) else ""
    return normalized_value if is_stable_reason_code(normalized_value) else normalized_fallback
