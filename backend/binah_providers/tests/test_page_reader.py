"""The page reader port: SSRF boundary first, typed refusal out."""

from __future__ import annotations

from django.test import SimpleTestCase, override_settings

from binah_providers.contracts import PageUnavailable
from binah_providers.page_fetch import (
    FetchedPage,
    FetchError,
    FetchFailureReason,
    FetchPolicy,
)
from binah_providers.page_reader import PageReaderSettings, PublicPageReader
from binah_providers.tests.fakes import public_resolver


class StubFetcher:
    def __init__(self, *, page: FetchedPage | None = None, failure: FetchError | None = None):
        self.page = page
        self.failure = failure
        self.urls: list[str] = []

    def fetch(self, url: str) -> FetchedPage:
        self.urls.append(url)
        if self.failure is not None:
            raise self.failure
        assert self.page is not None
        return self.page


def page(text: str = "read body") -> FetchedPage:
    return FetchedPage(
        url="https://example.com/",
        canonical_url="https://example.com/",
        text=text,
        status_code=200,
        fetched_at=1_700_000_000.0,
        content_type="text/html",
    )


class ReaderTest(SimpleTestCase):
    def test_a_readable_page_comes_back_as_text(self):
        fetcher = StubFetcher(page=page("Four people are over target."))
        reader = PublicPageReader(fetcher=fetcher)
        self.assertIn("over target", reader("example.com/report"))
        self.assertEqual(fetcher.urls, ["https://example.com/report"])

    def test_a_fetch_failure_becomes_a_plain_reason_with_its_code(self):
        for reason in (
            FetchFailureReason.TIMEOUT,
            FetchFailureReason.BLOCKED,
            FetchFailureReason.NOT_FOUND,
            FetchFailureReason.EMPTY_RENDER,
            FetchFailureReason.RATE_LIMITED,
        ):
            with self.subTest(reason=reason):
                reader = PublicPageReader(
                    fetcher=StubFetcher(failure=FetchError(reason))
                )
                with self.assertRaises(PageUnavailable) as caught:
                    reader("https://example.com/")
                self.assertEqual(caught.exception.code, reason.value)
                self.assertTrue(caught.exception.reason_text)

    def test_a_private_address_is_refused_before_the_fetcher_is_asked(self):
        fetcher = StubFetcher(page=page())
        reader = PublicPageReader(fetcher=fetcher)
        with self.assertRaises(PageUnavailable) as caught:
            reader("http://169.254.169.254/latest/meta-data")
        self.assertEqual(caught.exception.code, "invalid_url")
        self.assertEqual(fetcher.urls, [])

    @override_settings(
        BINAH_PROVIDERS={"secret_key": "", "autoregister": False, "pages_enabled": False}
    )
    def test_reading_switched_off_says_so(self):
        from binah_providers.page_reader import reader_settings

        settings = reader_settings()
        self.assertFalse(settings.enabled)
        reader = PublicPageReader(settings=settings, fetcher=StubFetcher(page=page()))
        with self.assertRaises(PageUnavailable) as caught:
            reader("https://example.com/")
        self.assertIn("not set up", str(caught.exception))

    def test_bounds_come_from_the_policy(self):
        settings = PageReaderSettings(policy=FetchPolicy(max_redirects=0))
        self.assertEqual(settings.policy.max_redirects, 0)
        reader = PublicPageReader(settings=settings, resolver=public_resolver())
        self.assertIn("over target", PublicPageReader(
            settings=settings, fetcher=StubFetcher(page=page("over target"))
        )("https://example.com/"))
        self.assertIsNotNone(reader)
