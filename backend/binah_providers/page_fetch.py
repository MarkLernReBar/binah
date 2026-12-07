"""Read one public page, once, with its failure typed honestly.

The rules this module keeps:

* **A refusal is a value.** :meth:`PageFetcher.try_fetch` always returns an
  outcome. :meth:`PageFetcher.fetch` raises :class:`FetchError`, which always
  carries a ``FetchFailureReason``. A caller that catches broadly therefore
  still has a reason to record, and cannot mistake "never read" for "read and
  found nothing".
* **The address is decided before the socket.** Every hop is resolved and
  classified by :mod:`binah_providers.ssrf`; the chosen address is pinned into
  the connection while the original hostname is presented in ``Host`` and used
  for TLS SNI and certificate verification. A redirect is a new hop and is
  judged again.
* **Bounds are explicit.** Timeout, body size, redirect count, content type and
  the readable-text size are policy, not accidents of the network.

``httpx`` is the transport because it is already a dependency of this build and
it lets a request carry ``extensions={'sni_hostname': host}``, which is what
makes address pinning compatible with certificate verification. The transport is
injectable, so every path below is tested without a network.
"""

from __future__ import annotations

import contextlib
import html
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Protocol
from urllib.parse import urljoin, urlsplit

from .contracts import PAGE_REASONS, PageUnavailable
from .ssrf import PinnedTarget, Resolver, public_host_addresses, resolve_pinned


class FetchFailureReason(str, Enum):
    """Why a page is not in hand. One value per next action an operator can take."""

    TIMEOUT = "timeout"
    RATE_LIMITED = "rate_limited"
    BLOCKED = "blocked"
    NOT_FOUND = "not_found"
    EMPTY_RENDER = "empty_render"
    TRANSPORT_ERROR = "transport_error"
    INVALID_URL = "invalid_url"
    BUDGET_EXHAUSTED = "budget_exhausted"
    PROVIDER_ERROR = "provider_error"
    TOO_LARGE = "too_large"


class FetchError(RuntimeError):
    """A page that could not be read, with a typed reason and no secret in the message."""

    def __init__(
        self,
        reason: FetchFailureReason,
        detail: str = "",
        *,
        status_code: int = 0,
        url: str = "",
    ):
        self.reason = reason
        self.detail = str(detail or "")
        self.status_code = int(status_code or 0)
        self.url = str(url or "")
        super().__init__(self.detail or reason.value)

    @property
    def reason_text(self) -> str:
        return PAGE_REASONS.get(self.reason.value, PAGE_REASONS["transport_error"])


@dataclass(frozen=True)
class FetchedPage:
    """One page as parsed text, plus what is needed to judge what was read."""

    url: str
    canonical_url: str
    text: str
    status_code: int
    fetched_at: float
    content_type: str = "text/plain"
    title: str = ""
    bytes_read: int = 0

    @property
    def observed_on(self) -> str:
        """The UTC calendar date the page was read, as an ISO date string."""

        return datetime.fromtimestamp(self.fetched_at, tz=timezone.utc).date().isoformat()


@dataclass(frozen=True)
class FetchOutcome:
    """The value form: exactly one of ``page`` and ``failure`` is set."""

    url: str
    page: FetchedPage | None = None
    failure: FetchError | None = None

    @property
    def ok(self) -> bool:
        return self.page is not None and self.failure is None


@dataclass(frozen=True)
class FetchPolicy:
    """Bounds for one fetch. Values are deliberately small and explicit."""

    timeout_seconds: float = 20.0
    connect_timeout_seconds: float = 5.0
    max_bytes: int = 3_000_000
    max_redirects: int = 3
    max_text_chars: int = 200_000
    user_agent: str = "BinahPageReader/1.0 (+provider layer)"
    allowed_content_types: tuple[str, ...] = (
        "text/html",
        "application/xhtml+xml",
        "text/plain",
        "text/markdown",
        "application/json",
        "text/xml",
        "application/xml",
    )

    def __post_init__(self) -> None:
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if self.max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        if self.max_redirects < 0:
            raise ValueError("max_redirects cannot be negative")


# ---------------------------------------------------------------------------
# The transport seam
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HttpRequest:
    """One GET, already decided: address pinned, host presented, bounds attached."""

    url: str
    headers: Mapping[str, str]
    extensions: Mapping[str, Any]
    timeout_seconds: float
    connect_timeout_seconds: float


class HttpResponse(Protocol):
    """The response surface the fetcher reads, and nothing more."""

    @property
    def status_code(self) -> int: ...

    @property
    def headers(self) -> Mapping[str, str]: ...

    @property
    def encoding(self) -> str | None: ...

    def iter_bytes(self) -> Iterable[bytes]: ...

    def close(self) -> None: ...


class Transport(Protocol):
    """Sends one prepared request. Injected in tests."""

    def send(self, request: HttpRequest) -> HttpResponse: ...


class _HttpxResponse:
    """Adapts an ``httpx`` streaming response to :class:`HttpResponse`."""

    def __init__(self, response: Any, client: Any) -> None:
        self._response = response
        self._client = client

    @property
    def status_code(self) -> int:
        return int(self._response.status_code)

    @property
    def headers(self) -> Mapping[str, str]:
        return dict(self._response.headers)

    @property
    def encoding(self) -> str | None:
        try:
            return self._response.encoding
        except (LookupError, AttributeError):
            return None

    def iter_bytes(self) -> Iterable[bytes]:
        return self._response.iter_bytes()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._response.close()
        with contextlib.suppress(Exception):
            self._client.close()


class HttpxTransport:
    """The production transport: one client per hop, no redirect following."""

    def send(self, request: HttpRequest) -> HttpResponse:
        import httpx

        client = httpx.Client(
            follow_redirects=False,
            timeout=httpx.Timeout(
                request.timeout_seconds, connect=request.connect_timeout_seconds
            ),
        )
        try:
            prepared = client.build_request(
                "GET",
                request.url,
                headers=dict(request.headers),
                extensions=dict(request.extensions),
            )
            response = client.send(prepared, stream=True)
        except Exception:
            with contextlib.suppress(Exception):
                client.close()
            raise
        return _HttpxResponse(response, client)


# ---------------------------------------------------------------------------
# Reading text out of markup
# ---------------------------------------------------------------------------

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_BLANKS = re.compile(r"\n{3,}")
_SPACES = re.compile(r"[ \t\u00a0]+")
_SCRIPT = re.compile(r"<(script|style|noscript|template)\b[^>]*>.*?</\1>", re.I | re.S)
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_BLOCK_END = re.compile(r"</(p|div|li|tr|h[1-6]|section|article|blockquote)>|<br\s*/?>", re.I)
_TAG = re.compile(r"<[^>]+>")
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_HTML_MARKER = re.compile(r"<(html|body|head|p|div)\b", re.I)


def clean_text(raw: str) -> str:
    """Normalise line endings, control characters and runs of blank space."""

    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL.sub("", text)
    text = "\n".join(_SPACES.sub(" ", line).strip() for line in text.split("\n"))
    return _BLANKS.sub("\n\n", text).strip()


def html_to_text(markup: str) -> tuple[str, str]:
    """Readable text and the page title from HTML, without a parser dependency."""

    title_match = _TITLE.search(markup)
    title = clean_text(html.unescape(_TAG.sub(" ", title_match.group(1)))) if title_match else ""
    body = _COMMENT.sub(" ", _SCRIPT.sub(" ", markup))
    body = _BLOCK_END.sub("\n", body)
    body = html.unescape(_TAG.sub(" ", body))
    return clean_text(body), title[:140]


def readable_text(body: str, content_type: str) -> tuple[str, str]:
    """``(text, title)`` for a response body, honouring what the server said it is."""

    is_html = "html" in content_type or bool(_HTML_MARKER.search(body[:2000]))
    if is_html:
        return html_to_text(body)
    text = clean_text(body)
    heading = re.search(r"^\s*#\s+(.+)$", text, re.M)
    return text, (clean_text(heading.group(1))[:120] if heading else "")


# ---------------------------------------------------------------------------
# The fetch itself
# ---------------------------------------------------------------------------


@dataclass
class PageFetcher:
    """Fetch one page: judged address, pinned connection, bounded body."""

    policy: FetchPolicy = field(default_factory=FetchPolicy)
    resolver: Resolver = public_host_addresses
    #: ``time.time`` in production; a counter in tests.
    clock: Callable[[], float] = time.time
    #: Injected transport. ``None`` builds the httpx one.
    transport: Transport | None = None

    def fetch(self, url: str) -> FetchedPage:
        """The page, or :class:`FetchError` carrying the typed reason."""

        current = str(url or "").strip()
        for hop in range(self.policy.max_redirects + 1):
            page, next_url = self._fetch_once(current)
            if page is not None:
                return page
            current = str(next_url)
            if hop == self.policy.max_redirects:
                raise FetchError(
                    FetchFailureReason.BUDGET_EXHAUSTED,
                    detail=f"more than {self.policy.max_redirects} redirects",
                    url=current,
                )
        raise FetchError(  # pragma: no cover - the loop always returns or raises
            FetchFailureReason.TRANSPORT_ERROR, detail="fetch loop ended without a result"
        )

    def try_fetch(self, url: str) -> FetchOutcome:
        """The value form, for callers that record a reason instead of raising."""

        try:
            return FetchOutcome(url=str(url or ""), page=self.fetch(url))
        except FetchError as failure:
            return FetchOutcome(url=str(url or ""), failure=failure)
        except PageUnavailable as refusal:
            return FetchOutcome(
                url=str(url or ""),
                failure=FetchError(
                    FetchFailureReason.INVALID_URL, detail=str(refusal), url=str(url or "")
                ),
            )

    # -- one hop ---------------------------------------------------------

    def _fetch_once(self, url: str) -> tuple[FetchedPage | None, str | None]:
        target = self._target(url)
        request = HttpRequest(
            url=_request_url(url, target),
            headers={
                "Host": target.host_header_value,
                "User-Agent": self.policy.user_agent,
                "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
                "Accept-Encoding": "gzip, deflate",
            },
            extensions=(
                {"sni_hostname": target.host} if target.scheme == "https" else {}
            ),
            timeout_seconds=self.policy.timeout_seconds,
            connect_timeout_seconds=self.policy.connect_timeout_seconds,
        )
        transport = self.transport if self.transport is not None else HttpxTransport()
        try:
            response = transport.send(request)
        except Exception as exc:  # noqa: BLE001 - every transport fault is typed
            raise _translate_transport_fault(exc, url=url) from exc
        try:
            return self._read_response(response, url=url)
        finally:
            with contextlib.suppress(Exception):
                response.close()

    def _target(self, url: str) -> PinnedTarget:
        try:
            return resolve_pinned(url, resolver=self.resolver)
        except PageUnavailable as refusal:
            raise FetchError(
                FetchFailureReason.INVALID_URL, detail=str(refusal), url=url
            ) from refusal

    def _read_response(self, response: HttpResponse, *, url: str) -> tuple[FetchedPage | None, str | None]:
        status = int(getattr(response, "status_code", 0) or 0)
        headers = getattr(response, "headers", {}) or {}

        if 300 <= status < 400:
            location = str(headers.get("Location", "") or headers.get("location", "")).strip()
            if not location:
                raise FetchError(
                    FetchFailureReason.TRANSPORT_ERROR,
                    detail="redirect without a location",
                    status_code=status,
                    url=url,
                )
            return None, urljoin(url, location)

        for codes, reason in (
            ({401, 403}, FetchFailureReason.BLOCKED),
            ({404, 410}, FetchFailureReason.NOT_FOUND),
            ({429}, FetchFailureReason.RATE_LIMITED),
        ):
            if status in codes:
                raise FetchError(
                    reason, detail=f"HTTP {status}", status_code=status, url=url
                )
        if status >= 500:
            raise FetchError(
                FetchFailureReason.PROVIDER_ERROR,
                detail=f"HTTP {status}",
                status_code=status,
                url=url,
            )
        if status < 200 or status >= 300:
            raise FetchError(
                FetchFailureReason.TRANSPORT_ERROR,
                detail=f"HTTP {status}",
                status_code=status,
                url=url,
            )

        content_type = str(_header(headers, "content-type")).split(";")[0].strip().lower()
        if content_type and not _content_type_allowed(content_type, self.policy):
            raise FetchError(
                FetchFailureReason.BLOCKED,
                detail=f"content type {content_type}",
                status_code=status,
                url=url,
            )

        body, bytes_read = _read_bounded(response, self.policy.max_bytes, status=status, url=url)
        if not body.strip():
            raise FetchError(
                FetchFailureReason.EMPTY_RENDER,
                detail="empty body",
                status_code=status,
                url=url,
            )
        if b"\x00" in body[:1024]:
            raise FetchError(
                FetchFailureReason.BLOCKED,
                detail="binary body",
                status_code=status,
                url=url,
            )

        encoding = str(getattr(response, "encoding", "") or "").strip() or "utf-8"
        try:
            decoded = body.decode(encoding, errors="replace")
        except LookupError:
            decoded = body.decode("utf-8", errors="replace")

        text, title = readable_text(decoded, content_type or "text/plain")
        if len(text) > self.policy.max_text_chars:
            text = text[: self.policy.max_text_chars].rstrip()
        if not text:
            raise FetchError(
                FetchFailureReason.EMPTY_RENDER,
                detail="no readable text",
                status_code=status,
                url=url,
            )
        return (
            FetchedPage(
                url=url,
                canonical_url=url,
                text=text,
                status_code=status,
                fetched_at=float(self.clock()),
                content_type=content_type or "text/plain",
                title=title,
                bytes_read=bytes_read,
            ),
            None,
        )


def _header(headers: Mapping[str, str], name: str) -> str:
    for key, value in headers.items():
        if str(key).lower() == name:
            return str(value or "")
    return ""


def _request_url(url: str, target: PinnedTarget) -> str:
    parts = urlsplit(url)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    return f"{target.request_url_base}{path}"


def _content_type_allowed(content_type: str, policy: FetchPolicy) -> bool:
    return any(
        content_type == allowed or content_type.startswith(f"{allowed};")
        for allowed in policy.allowed_content_types
    )


def _read_bounded(
    response: HttpResponse, max_bytes: int, *, status: int = 0, url: str = ""
) -> tuple[bytes, int]:
    """Read at most ``max_bytes``; a larger body is refused, never silently cut."""

    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise FetchError(
                FetchFailureReason.TOO_LARGE,
                detail=f"body over {max_bytes} bytes",
                status_code=status,
                url=url,
            )
        chunks.append(bytes(chunk))
    return b"".join(chunks), total


def _translate_transport_fault(exc: Exception, *, url: str) -> FetchError:
    """Map a transport exception onto a typed reason, without leaking its text."""

    name = type(exc).__name__.lower()
    text = str(exc).lower()
    if "timeout" in name or "timed out" in text:
        return FetchError(FetchFailureReason.TIMEOUT, detail=type(exc).__name__, url=url)
    if "toomanyredirects" in name:
        return FetchError(FetchFailureReason.BUDGET_EXHAUSTED, detail=type(exc).__name__, url=url)
    if "ssl" in name or "certificate" in text or "connect" in name:
        return FetchError(FetchFailureReason.TRANSPORT_ERROR, detail=type(exc).__name__, url=url)
    return FetchError(FetchFailureReason.TRANSPORT_ERROR, detail=type(exc).__name__, url=url)


__all__ = [
    "FetchError",
    "FetchFailureReason",
    "FetchOutcome",
    "FetchPolicy",
    "FetchedPage",
    "HttpRequest",
    "HttpResponse",
    "HttpxTransport",
    "PageFetcher",
    "Transport",
    "clean_text",
    "html_to_text",
    "readable_text",
]
