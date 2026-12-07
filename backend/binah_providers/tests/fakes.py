"""Test doubles for the transport seam. No network, no real client."""

from __future__ import annotations

from collections.abc import Iterable, Mapping


class FakeResponse:
    """A response with a bounded body and the surface the fetcher reads."""

    def __init__(
        self,
        *,
        status_code: int = 200,
        body: bytes | str = b"",
        headers: Mapping[str, str] | None = None,
        encoding: str = "utf-8",
    ) -> None:
        self.status_code = status_code
        self._body = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        self.headers = dict(headers or {})
        self.encoding: str | None = encoding
        self.closed = False

    def iter_bytes(self) -> Iterable[bytes]:
        for start in range(0, len(self._body), 65536):
            yield self._body[start : start + 65536]

    def close(self) -> None:
        self.closed = True


class FakeTransport:
    """Answers one queued response group per hop and records every request."""

    def __init__(self, *groups: Iterable[FakeResponse]) -> None:
        self._groups = [list(group) for group in groups]
        self.requests: list = []
        self.responses: list[FakeResponse] = []

    def send(self, request):  # noqa: ANN001 - the transport protocol
        self.requests.append(request)
        if not self._groups:
            raise AssertionError("the fetcher made more requests than the test queued")
        group = self._groups.pop(0)
        if not group:
            raise AssertionError("the queued response group was empty")
        response = group.pop(0)
        self.responses.append(response)
        return response


class RaisingTransport:
    """A transport whose ``send`` raises, for fault mapping tests."""

    def __init__(self, error: Exception) -> None:
        self._error = error
        self.requests: list = []

    def send(self, request):  # noqa: ANN001 - the transport protocol
        self.requests.append(request)
        raise self._error


def public_resolver(*addresses: str):
    """A resolver that answers the same public addresses for any host."""

    def resolve(_hostname: str) -> tuple[str, ...]:
        return tuple(addresses or ("93.184.216.34",))

    return resolve
