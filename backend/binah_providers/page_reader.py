"""The registered page reader: one public page, as text, through the SSRF boundary.

This is the callable the knowledge surface registers and calls with a URL. It
performs the fetch itself (no third-party retrieval credential is involved), so
the reader exists in every deployment; a deployment can still switch page
reading off, and then the refusal says so instead of pretending the page was
empty.

Every refusal is :class:`PageUnavailable` with the typed fetch reason as its
code and the shared plain-English reason as its message. The caller renders the
message; nothing here mentions an internal detail.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .config import fetch_policy, providers_setting
from .contracts import PAGE_READER_UNAVAILABLE, PAGE_REASONS, PageUnavailable
from .page_fetch import FetchError, FetchPolicy, PageFetcher
from .ssrf import Resolver, public_host_addresses, validate_page_url


@dataclass(frozen=True)
class PageReaderSettings:
    """Whether page reading is on, and the bounds it runs under."""

    enabled: bool = True
    policy: FetchPolicy = field(default_factory=FetchPolicy)


def reader_settings() -> PageReaderSettings:
    from .config_values import parse_bool_value

    raw = providers_setting("pages_enabled", True)
    return PageReaderSettings(
        enabled=parse_bool_value(raw, name="pages_enabled"),
        policy=fetch_policy(),
    )


class PublicPageReader:
    """``read(url) -> text`` for one organization, with the SSRF boundary applied."""

    def __init__(
        self,
        *,
        settings: PageReaderSettings | None = None,
        fetcher: PageFetcher | None = None,
        resolver: Resolver = public_host_addresses,
    ) -> None:
        self._settings = settings or reader_settings()
        self._fetcher = fetcher or PageFetcher(
            policy=self._settings.policy, resolver=resolver
        )

    def __call__(self, url: str) -> str:
        return self.read(url)

    def read(self, url: str) -> str:
        if not self._settings.enabled:
            raise PageUnavailable("blocked", PAGE_READER_UNAVAILABLE)
        try:
            safe_url = validate_page_url(url)
        except PageUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - an unexpected parse fault is a refusal
            raise PageUnavailable(
                "invalid_url", PAGE_REASONS["invalid_url"]
            ) from exc
        try:
            page = self._fetcher.fetch(safe_url)
        except FetchError as failure:
            raise PageUnavailable(failure.reason.value, failure.reason_text) from failure
        return page.text


def page_reader_factory(
    organization: Any,  # noqa: ARG001 - the port is called with the organization
    *,
    settings: PageReaderSettings | None = None,
    resolver: Resolver = public_host_addresses,
) -> PublicPageReader:
    """The factory the port expects: ``factory(organization) -> read(url) -> text``."""

    return PublicPageReader(settings=settings, resolver=resolver)


__all__ = [
    "PageReaderSettings",
    "PublicPageReader",
    "page_reader_factory",
    "reader_settings",
]
