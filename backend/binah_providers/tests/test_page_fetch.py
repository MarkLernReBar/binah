"""The page fetcher: typed reasons, pinned address, bounded body."""

from __future__ import annotations

from django.test import SimpleTestCase

from binah_providers.page_fetch import (
    FetchError,
    FetchFailureReason,
    FetchPolicy,
    PageFetcher,
    clean_text,
    html_to_text,
)
from binah_providers.tests.fakes import (
    FakeResponse,
    FakeTransport,
    RaisingTransport,
    public_resolver,
)


def fetcher(*groups, policy: FetchPolicy | None = None, resolver=None) -> PageFetcher:
    return PageFetcher(
        policy=policy or FetchPolicy(timeout_seconds=5.0, connect_timeout_seconds=2.0),
        resolver=resolver or public_resolver("93.184.216.34"),
        clock=lambda: 1_700_000_000.0,
        transport=FakeTransport(*groups),
    )


class HtmlReadingTest(SimpleTestCase):
    def test_markup_becomes_text_with_its_title(self):
        markup = (
            "<html><head><title>Q3 Capacity Report</title>"
            "<style>.x{color:red}</style></head><body>"
            "<h1>Capacity</h1><p>Four people over target.</p>"
            "<script>alert('x')</script><div>Second line</div></body></html>"
        )
        text, title = html_to_text(markup)
        self.assertEqual(title, "Q3 Capacity Report")
        self.assertIn("Capacity", text)
        self.assertIn("Second line", text)
        self.assertNotIn("alert", text)
        self.assertNotIn("color:red", text)

    def test_clean_text_collapses_whitespace_and_control_characters(self):
        self.assertEqual(clean_text("a\r\n\r\n\r\n  b \x00c"), "a\n\nb c")


class FetchTest(SimpleTestCase):
    def test_successful_fetch_is_pinned_and_presents_the_host(self):
        transport = FakeTransport(
            [
                FakeResponse(
                    body="<html><title>T</title><p>hello</p></html>",
                    headers={"Content-Type": "text/html; charset=utf-8"},
                )
            ]
        )
        page_fetcher = PageFetcher(
            resolver=public_resolver("93.184.216.34"),
            clock=lambda: 1_700_000_000.0,
            transport=transport,
        )
        page = page_fetcher.fetch("https://example.com/reports/q3?x=1")
        self.assertEqual(page.status_code, 200)
        self.assertIn("hello", page.text)
        self.assertEqual(page.title, "T")
        self.assertEqual(page.observed_on, "2023-11-14")

        request = transport.requests[0]
        self.assertEqual(request.url, "https://93.184.216.34/reports/q3?x=1")
        self.assertEqual(request.headers["Host"], "example.com")
        self.assertEqual(request.extensions, {"sni_hostname": "example.com"})
        self.assertEqual(request.timeout_seconds, 20.0)
        # The response is closed even on the happy path.
        self.assertTrue(transport.responses[0].closed)

    def test_redirect_is_resolved_again_and_judged(self):
        transport = FakeTransport(
            [FakeResponse(status_code=302, headers={"Location": "/elsewhere"})],
            [FakeResponse(body="<p>landed</p>", headers={"Content-Type": "text/html"})],
        )
        page_fetcher = PageFetcher(
            resolver=public_resolver("93.184.216.34"), transport=transport
        )
        page = page_fetcher.fetch("https://example.com/start")
        self.assertIn("landed", page.text)
        self.assertEqual(transport.requests[1].url, "https://93.184.216.34/elsewhere")
        self.assertEqual(transport.requests[1].headers["Host"], "example.com")

    def test_a_relative_redirect_keeps_the_same_host(self):
        transport = FakeTransport(
            [FakeResponse(status_code=301, headers={"location": "next"})],
            [FakeResponse(body="ok", headers={"Content-Type": "text/plain"})],
        )
        page = PageFetcher(resolver=public_resolver("93.184.216.34"), transport=transport).fetch(
            "https://example.com/a/b"
        )
        self.assertIn("ok", page.text)
        self.assertEqual(transport.requests[1].url, "https://93.184.216.34/a/next")

    def test_redirect_to_a_private_address_is_refused(self):
        def resolver(host: str) -> tuple[str, ...]:
            return ("127.0.0.1",) if host == "internal.example" else ("93.184.216.34",)

        transport = FakeTransport(
            [FakeResponse(status_code=301, headers={"Location": "http://internal.example/"})]
        )
        page_fetcher = PageFetcher(resolver=resolver, transport=transport)
        with self.assertRaises(FetchError) as caught:
            page_fetcher.fetch("https://example.com/start")
        self.assertEqual(caught.exception.reason, FetchFailureReason.INVALID_URL)
        self.assertEqual(len(transport.requests), 1)

    def test_redirect_budget_is_finite(self):
        transport = FakeTransport(
            *[[FakeResponse(status_code=302, headers={"Location": "/again"})] for _ in range(4)]
        )
        page_fetcher = PageFetcher(
            resolver=public_resolver("93.184.216.34"),
            policy=FetchPolicy(max_redirects=2),
            transport=transport,
        )
        with self.assertRaises(FetchError) as caught:
            page_fetcher.fetch("https://example.com/start")
        self.assertEqual(caught.exception.reason, FetchFailureReason.BUDGET_EXHAUSTED)

    def test_a_redirect_without_a_location_is_a_transport_fault(self):
        page_fetcher = fetcher([FakeResponse(status_code=302)])
        with self.assertRaises(FetchError) as caught:
            page_fetcher.fetch("https://example.com/")
        self.assertEqual(caught.exception.reason, FetchFailureReason.TRANSPORT_ERROR)

    def test_http_status_maps_to_a_typed_reason(self):
        for status, reason in (
            (401, FetchFailureReason.BLOCKED),
            (403, FetchFailureReason.BLOCKED),
            (404, FetchFailureReason.NOT_FOUND),
            (410, FetchFailureReason.NOT_FOUND),
            (429, FetchFailureReason.RATE_LIMITED),
            (500, FetchFailureReason.PROVIDER_ERROR),
            (418, FetchFailureReason.TRANSPORT_ERROR),
        ):
            with self.subTest(status=status):
                page_fetcher = fetcher([FakeResponse(status_code=status)])
                with self.assertRaises(FetchError) as caught:
                    page_fetcher.fetch("https://example.com/")
                self.assertEqual(caught.exception.reason, reason)
                self.assertEqual(caught.exception.status_code, status)

    def test_empty_body_and_binary_body_are_different_refusals(self):
        empty = fetcher([FakeResponse(body="", headers={"Content-Type": "text/html"})])
        with self.assertRaises(FetchError) as caught:
            empty.fetch("https://example.com/")
        self.assertEqual(caught.exception.reason, FetchFailureReason.EMPTY_RENDER)

        binary = fetcher([FakeResponse(body=b"\x00\x01\x02", headers={})])
        with self.assertRaises(FetchError) as caught:
            binary.fetch("https://example.com/")
        self.assertEqual(caught.exception.reason, FetchFailureReason.BLOCKED)
        self.assertIn("binary", caught.exception.detail)

    def test_empty_after_markup_reduction_is_an_empty_render(self):
        markup = fetcher(
            [
                FakeResponse(
                    body="<html><script>x()</script></html>",
                    headers={"Content-Type": "text/html"},
                )
            ]
        )
        with self.assertRaises(FetchError) as caught:
            markup.fetch("https://example.com/")
        self.assertEqual(caught.exception.reason, FetchFailureReason.EMPTY_RENDER)

    def test_unreadable_content_type_is_refused(self):
        page_fetcher = fetcher(
            [FakeResponse(body=b"%PDF-1.4", headers={"Content-Type": "application/pdf"})]
        )
        with self.assertRaises(FetchError) as caught:
            page_fetcher.fetch("https://example.com/doc.pdf")
        self.assertEqual(caught.exception.reason, FetchFailureReason.BLOCKED)

    def test_oversized_body_is_refused_not_truncated(self):
        page_fetcher = fetcher(
            [FakeResponse(body=b"a" * 5000, headers={"Content-Type": "text/plain"})],
            policy=FetchPolicy(max_bytes=1000),
        )
        with self.assertRaises(FetchError) as caught:
            page_fetcher.fetch("https://example.com/big")
        self.assertEqual(caught.exception.reason, FetchFailureReason.TOO_LARGE)

    def test_transport_faults_are_typed(self):
        import httpx

        page_fetcher = PageFetcher(
            resolver=public_resolver("93.184.216.34"),
            transport=RaisingTransport(httpx.ReadTimeout("slow")),
        )
        with self.assertRaises(FetchError) as caught:
            page_fetcher.fetch("https://example.com/")
        self.assertEqual(caught.exception.reason, FetchFailureReason.TIMEOUT)

    def test_a_connect_fault_is_a_transport_error(self):
        import httpx

        page_fetcher = PageFetcher(
            resolver=public_resolver("93.184.216.34"),
            transport=RaisingTransport(httpx.ConnectError("refused")),
        )
        with self.assertRaises(FetchError) as caught:
            page_fetcher.fetch("https://example.com/")
        self.assertEqual(caught.exception.reason, FetchFailureReason.TRANSPORT_ERROR)

    def test_try_fetch_returns_the_reason_as_a_value(self):
        page_fetcher = fetcher([FakeResponse(status_code=404)])
        outcome = page_fetcher.try_fetch("https://example.com/missing")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.failure.reason, FetchFailureReason.NOT_FOUND)
        self.assertIn("not found", outcome.failure.reason_text.lower())

    def test_invalid_url_is_a_refusal_not_an_exception_type_leak(self):
        page_fetcher = fetcher()
        outcome = page_fetcher.try_fetch("http://127.0.0.1/admin")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.failure.reason, FetchFailureReason.INVALID_URL)

    def test_an_http_hop_carries_no_sni_extension(self):
        transport = FakeTransport(
            [FakeResponse(body="ok", headers={"Content-Type": "text/plain"})]
        )
        PageFetcher(resolver=public_resolver("93.184.216.34"), transport=transport).fetch(
            "http://example.com/x"
        )
        self.assertEqual(transport.requests[0].extensions, {})
