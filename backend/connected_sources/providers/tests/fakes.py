"""The fake provider transport: queued answers, recorded requests, no sockets."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from connected_sources.providers.http import Response


def json_response(
    payload: Any,
    *,
    status: int = 200,
    headers: Mapping[str, str] | None = None,
) -> Response:
    """A response carrying a JSON body, the way a provider answers."""

    body = json.dumps(payload).encode("utf-8")
    merged = {"content-type": "application/json"}
    merged.update(dict(headers or {}))
    return Response(status=status, headers=merged, body=body)


def text_response(
    body: str,
    *,
    status: int = 200,
    headers: Mapping[str, str] | None = None,
) -> Response:
    """A response whose body is not JSON, for the refusal path."""

    return Response(status=status, headers=dict(headers or {}), body=body.encode("utf-8"))


class FakeTransport:
    """Answers one queued response per request and records every request.

    A test that queues fewer answers than the adapter asks for gets an explicit
    failure rather than a hang or a silent empty page: an extra request is a bug
    in the adapter, not in the test.
    """

    def __init__(self, *responses: Response) -> None:
        self._queue = list(responses)
        self.requests: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
        form: Mapping[str, str] | None = None,
        timeout: float = 0.0,
    ) -> Response:
        self.requests.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers or {}),
                "params": dict(params or {}),
                "body": dict(body or {}),
                "form": dict(form or {}),
                "timeout": timeout,
            }
        )
        if not self._queue:
            raise AssertionError(
                f"the adapter made more requests than the test queued: {method} {url}"
            )
        return self._queue.pop(0)

    @property
    def remaining(self) -> int:
        return len(self._queue)


def header(request: Mapping[str, Any], name: str) -> str:
    """A recorded request header, matched without regard to case."""

    wanted = name.lower()
    for key, value in (request.get("headers") or {}).items():
        if key.lower() == wanted:
            return str(value)
    return ""


def authorization_present(transport: FakeTransport) -> bool:
    return any(header(request, "authorization") for request in transport.requests)
