"""The HTTP seam: fixed origins, bounded bodies, and the real client under a mock."""

from __future__ import annotations

import json
import unittest

import httpx

from connected_sources.providers import ProviderError
from connected_sources.providers.http import (
    HttpxTransport,
    Response,
    current_transport,
    fixed_url,
    use_transport,
)


class FixedUrlTest(unittest.TestCase):
    def test_a_path_is_appended_to_the_constant_origin(self):
        self.assertEqual(
            fixed_url("https://api.github.com", "/repos/acme/widgets"),
            "https://api.github.com/repos/acme/widgets",
        )

    def test_params_are_sorted_so_a_url_is_comparable(self):
        self.assertEqual(
            fixed_url("https://slack.com", "/api/x", {"limit": "2", "channel": "C1"}),
            "https://slack.com/api/x?channel=C1&limit=2",
        )

    def test_a_path_that_could_escape_the_origin_is_a_programming_error(self):
        for path in (
            "https://evil.test/x",
            "//evil.test/x",
            "/repos/../../etc/passwd",
            "/api/x y",
            "api/x",
            "/api/../x",
        ):
            with self.assertRaises(ValueError):
                fixed_url("https://api.github.com", path)

    def test_a_non_https_origin_is_refused(self):
        with self.assertRaises(ValueError):
            fixed_url("http://api.github.com", "/repos/acme/widgets")


class ResponseTest(unittest.TestCase):
    def test_headers_are_matched_without_case_and_json_is_parsed(self):
        response = Response(
            status=200,
            headers={"Retry-After": "7", "Content-Type": "application/json"},
            body=json.dumps({"ok": True}).encode("utf-8"),
        )
        self.assertEqual(response.header("retry-after"), "7")
        self.assertEqual(response.json(), {"ok": True})
        self.assertEqual(response.retry_after(now=0.0), 7.0)

    def test_a_reset_timestamp_becomes_a_wait(self):
        response = Response(status=403, headers={"x-ratelimit-reset": "1100"}, body=b"{}")
        self.assertEqual(response.retry_after(now=1000.0), 100.0)

    def test_a_body_that_is_not_json_is_a_typed_refusal(self):
        with self.assertRaises(ProviderError) as caught:
            Response(status=200, headers={}, body=b"<html>").json()
        self.assertEqual(caught.exception.code, "response_invalid")


class HttpxTransportTest(unittest.TestCase):
    """The production transport, driven through ``httpx.MockTransport``."""

    def test_a_request_reaches_the_mock_and_its_answer_comes_back(self):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                headers={"content-type": "application/json", "link": '<x>; rel="next"'},
                content=b'{"ok": true}',
            )

        transport = HttpxTransport(httpx.MockTransport(handler))
        response = transport.request(
            "GET",
            "https://api.github.com/repos/acme/widgets/issues",
            headers={"Accept": "application/vnd.github+json", "Authorization": "Bearer ghp_x"},
            params={"per_page": "100", "page": "2"},
        )

        self.assertEqual(len(seen), 1)
        request = seen[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.headers["authorization"], "Bearer ghp_x")
        self.assertEqual(request.url.params["page"], "2")
        self.assertEqual(request.url.params["per_page"], "100")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.json(), {"ok": True})
        self.assertEqual(response.header("link"), '<x>; rel="next"')

    def test_a_body_is_sent_as_json_when_one_is_given(self):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"results": []})

        transport = HttpxTransport(httpx.MockTransport(handler))
        transport.request(
            "POST",
            "https://api.hubapi.com/crm/v3/objects/0-3/search",
            headers={"Content-Type": "application/json"},
            body={"limit": 1, "filterGroups": []},
        )
        self.assertEqual(json.loads(seen[0].content), {"limit": 1, "filterGroups": []})

    def test_a_connection_fault_is_transport_error_not_an_empty_page(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route", request=request)

        transport = HttpxTransport(httpx.MockTransport(handler))
        with self.assertRaises(ProviderError) as caught:
            transport.request("GET", "https://api.github.com/repos/acme/widgets")
        self.assertEqual(caught.exception.code, "transport_error")
        self.assertIn("ConnectError", str(caught.exception))

    def test_a_redirect_is_not_followed(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"location": "https://evil.test/x"})

        transport = HttpxTransport(httpx.MockTransport(handler))
        response = transport.request("GET", "https://api.github.com/repos/acme/widgets")
        self.assertEqual(response.status, 302)


class SwapTransportTest(unittest.TestCase):
    def test_the_injected_transport_is_used_and_then_restored(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True})

        injected = HttpxTransport(httpx.MockTransport(handler))
        with use_transport(lambda: injected):
            self.assertIs(current_transport(), injected)
        self.assertIsNot(current_transport(), injected)


if __name__ == "__main__":
    unittest.main()
