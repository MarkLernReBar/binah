"""The connected-source adapters: one provider per module, one contract for all.

A connection names a provider and a locator. This package turns that pair into
material with a stable identity and a checkpoint:

``validate_locator(provider, locator) -> str``
    The normalised locator, or :class:`ProviderError`. Pure: no request, so a
    form can reject a typo before anything is stored.

``pull_page(provider, locator, token, cursor) -> PullPage``
    One page of :class:`SourceItem`, the checkpoint for the next call, and
    ``has_more``. The cursor stays valid after a successful final page, and a
    re-delivered item keeps the provider's own time on it.

Three properties this package keeps, because the product depends on them:

* **Public material only.** A direct message, a private channel or a private
  repository is refused with ``locator_not_public``/``locator_unsupported``
  before its content is read. That is checked against the provider's own record,
  not only against the shape of the locator.
* **A refusal is never an empty page.** Every failure raises
  :class:`ProviderError` with a stable ``code`` and no credential or response
  body in its text. An empty ``PullPage`` means the provider said there was
  nothing new.
* **A checkpoint is never silently discarded.** A cursor that cannot be read is
  ``cursor_invalid``; a cursor the provider will not accept is
  ``cursor_expired``. Neither is quietly upgraded to "start again", because that
  would hide a gap in what was read.

The modules hold the documented limits of each provider, and ``README.md`` in
this package states them for the service that schedules the reads.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import github as _github
from . import hubspot as _hubspot
from . import slack as _slack
from .contracts import ProviderError, PullPage, SourceItem, coerce_cursor

#: Wire/contract generation of this adapter boundary.
__version__ = "v1"

#: Provider name to module. A provider is added here or it does not exist.
PROVIDERS: dict[str, Any] = {
    "github": _github,
    "hubspot": _hubspot,
    "slack": _slack,
}


def provider_names() -> tuple[str, ...]:
    """The provider names this build can read, sorted."""

    return tuple(sorted(PROVIDERS))


def _module_for(provider: str) -> Any:
    name = str(provider or "").strip().lower()
    module = PROVIDERS.get(name)
    if module is None:
        raise ProviderError(
            "provider_unknown",
            f"There is no adapter for {name or 'an unnamed provider'}.",
        )
    return module


def validate_locator(provider: str, locator: str) -> str:
    """The normalised locator, or a :class:`ProviderError` naming what to fix."""

    return _module_for(provider).validate_locator(locator)


def pull_page(
    provider: str,
    locator: str,
    token: str,
    cursor: Mapping[str, Any] | None = None,
    *,
    transport: Any = None,
) -> PullPage:
    """One page of material, plus the checkpoint for the next call.

    ``transport`` is the seam tests use; production calls leave it unset and the
    provider module's default HTTP transport is used. ``cursor`` is the dict that
    a previous :class:`PullPage` returned, and ``None`` or ``{}`` on a first read.
    """

    module = _module_for(provider)
    state = coerce_cursor(cursor)
    return module.pull_page(locator, token, state, transport=transport)


__all__ = [
    "PROVIDERS",
    "ProviderError",
    "PullPage",
    "SourceItem",
    "__version__",
    "provider_names",
    "pull_page",
    "validate_locator",
]
