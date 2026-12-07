"""Environment reads with a default, so a setting has exactly one spelling.

``python-decouple`` is what the source tree used; this product already reads its
settings with ``os.getenv``, and adding a dependency for six integer reads would
put a second settings convention in one process. The conversion is deliberate and
narrow: ``cast`` is either ``int`` or ``float``, and an unparseable value RAISES
rather than silently falling back to the default -- a lease configured to
"3600s" instead of ``3600`` is a configuration mistake that would otherwise show
up as a lease several thousand times too short.
"""

from __future__ import annotations

import os
from typing import Any, Callable


def env(name: str, *, default: Any = None, cast: Callable[[str], Any] | None = None) -> Any:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    if cast is None:
        return raw
    try:
        return cast(raw.strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a {cast.__name__}, got {raw!r}") from exc
