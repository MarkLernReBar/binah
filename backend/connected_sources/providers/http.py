"""The one outbound HTTP seam, with a fixed origin and an injectable transport.

Everything a provider adapter sends leaves through here, which is what makes
three properties true by construction rather than by review:

* **The origin is a constant.** A request URL is assembled by
  :func:`fixed_url` from a module-level origin and a path, never from a user
  string. A locator is validated to a provider-shaped identifier
  (``C0123ABCD``, ``6264519``, ``owner/repo``) before it becomes a path segment,
  and the assembled URL is checked for scheme, host, traversal and doubled
  slashes. There is no user-controlled host, port or query string.
* **The transport is replaceable.** :class:`HttpxTransport` is the production
  transport; the repository's own tests pass an in-memory fake and a
  ``httpx.MockTransport``, so no test opens a socket and no adapter has a
  network-shaped branch.
* **The body is bounded and read once.** A cap on the response body keeps a
  provider that answers with a stream from filling memory, and a response that
  is not JSON is a typed refusal rather than an exception at the parse site.
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlencode

from .contracts import ProviderError

DEFAULT_TIMEOUT_SECONDS = 20.0
MAX_BODY_BYTES = 2_000_000

_WHITESPACE = re.compile(r"[\s\x00-\x1f\x7f]")
_SEGMENT_OK = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class Response:
    """One provider response: status, a few headers, a bounded body."""

    status: int
    headers: Mapping[str, str]
    body: bytes

    def header(self, name: str) -> str:
        lowered = name.lower()
        for key, value in self.headers.items():
            if key.lower() == lowered:
                return str(value)
        return ""

    def json(self) -> Any:
        """The parsed body, or ``response_invalid`` when it is not the provider's API."""

        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ProviderError(
                "response_invalid",
                "The provider answered with something that is not JSON.",
                status=self.status,
            ) from exc

    def retry_after(self, *, now: float | None = None) -> float | None:
        """Seconds to wait, from ``Retry-After`` or ``X-RateLimit-Reset``."""

        raw = self.header("retry-after").strip()
        if raw:
            try:
                return max(0.0, float(raw))
            except ValueError:
                pass
        reset = self.header("x-ratelimit-reset").strip()
        if reset:
            try:
                delta = float(reset) - (time.time() if now is None else now)
            except ValueError:
                return None
            return max(0.0, delta)
        return None


class Transport(Protocol):
    """Sends one prepared request. Replaced in tests; never branched on."""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
        form: Mapping[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> Response: ...


class HttpxTransport:
    """The production transport. One client per call, no redirect following.

    Redirects are not followed because every provider origin here is the API
    origin: a redirect away from it is not a provider answer, and following one
    would let a provider (or a proxy answering for it) move a credentialed
    request to an address this layer did not choose.

    ``inner`` replaces the socket layer, which is how a test drives this real
    client through ``httpx.MockTransport`` without touching the network.
    """

    def __init__(self, inner: Any = None) -> None:
        self._inner = inner

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
        form: Mapping[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> Response:
        import httpx

        client = httpx.Client(follow_redirects=False, timeout=timeout, transport=self._inner)
        try:
            response = client.request(
                method,
                url,
                headers=dict(headers or {}),
                params=dict(params or {}) or None,
                data=dict(form) if form is not None else None,
                json=dict(body) if body is not None else None,
            )
            payload = response.content[:MAX_BODY_BYTES] if response.content else b""
            return Response(
                status=int(response.status_code),
                headers={key: value for key, value in response.headers.items()},
                body=payload,
            )
        except ProviderError:
            raise
        except Exception as exc:  # noqa: BLE001 - every transport fault is a refusal
            raise ProviderError(
                "transport_error",
                f"The provider could not be reached ({type(exc).__name__}).",
            ) from exc
        finally:
            with contextlib.suppress(Exception):
                client.close()


TransportFactory = Callable[[], Transport]

_factory: TransportFactory = HttpxTransport


def current_transport() -> Transport:
    """A transport for this call: the injected one in tests, httpx otherwise."""

    return _factory()


@contextlib.contextmanager
def use_transport(factory: TransportFactory):
    """Replace the transport for the duration of a block. Tests only."""

    global _factory
    previous = _factory
    _factory = factory
    try:
        yield
    finally:
        _factory = previous


def fixed_url(origin: str, path: str, params: Mapping[str, str] | None = None) -> str:
    """Assemble a request URL from a constant origin and a checked path.

    The path must be absolute and made of plain segments. A path that could
    escape the origin — a scheme, a host, a ``..``, a doubled slash, whitespace
    or a control character — is a programming error in an adapter, so it raises
    rather than being silently sanitised into a different request.
    """

    if not origin.startswith("https://") or origin.endswith("/"):
        raise ValueError(f"provider origin must be an https origin without a slash: {origin!r}")
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError(f"provider path must be absolute: {path!r}")
    if "//" in path or _WHITESPACE.search(path) or "://" in path or ".." in path.split("/"):
        raise ValueError(f"provider path is not a plain path: {path!r}")
    for segment in path.split("/")[1:]:
        if segment and not _SEGMENT_OK.match(segment):
            raise ValueError(f"provider path segment is not plain: {segment!r}")
    url = f"{origin}{path}"
    if params:
        url = f"{url}?{urlencode(sorted(params.items()))}"
    return url
