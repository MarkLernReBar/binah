"""The boundary values: identity, timezone, cursor shape, and safe refusals."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from connected_sources.providers import (
    PROVIDERS,
    ProviderError,
    PullPage,
    SourceItem,
    provider_names,
    pull_page,
    validate_locator,
)
from connected_sources.providers.contracts import ERROR_CODES, coerce_cursor, redact

AWARE = datetime(2026, 1, 5, 9, 30, tzinfo=timezone.utc)


def item(**overrides) -> SourceItem:
    values = {
        "external_id": "C0123ABCD:1.0",
        "title": "Q3 capacity",
        "text": "Four people over target.",
        "url": "https://example.test/archives/C0123ABCD/p1000000000",
        "changed_at": AWARE,
    }
    values.update(overrides)
    return SourceItem(**values)


class SourceItemTest(unittest.TestCase):
    def test_a_naive_time_is_refused_rather_than_guessed(self):
        naive = datetime(2026, 1, 5, 9, 30)
        with self.assertRaises(ValueError):
            item(changed_at=naive)

    def test_identity_and_url_are_required(self):
        with self.assertRaises(ValueError):
            item(external_id="  ")
        with self.assertRaises(ValueError):
            item(url="")

    def test_text_may_be_empty_but_must_be_a_string(self):
        self.assertEqual(item(text="").text, "")
        with self.assertRaises(TypeError):
            item(text=None)

    def test_as_dict_serialises_the_provider_time(self):
        self.assertEqual(item().as_dict()["changed_at"], "2026-01-05T09:30:00+00:00")


class PullPageTest(unittest.TestCase):
    def test_items_must_be_a_tuple_of_source_items(self):
        with self.assertRaises(TypeError):
            PullPage(items=[item()], cursor={}, has_more=False)
        with self.assertRaises(TypeError):
            PullPage(items=({"external_id": "x"},), cursor={}, has_more=False)

    def test_cursor_must_be_json_scalars(self):
        with self.assertRaises(ValueError):
            PullPage(items=(), cursor={"watermark": AWARE}, has_more=False)

    def test_cursor_must_be_a_dict(self):
        with self.assertRaises(TypeError):
            PullPage(items=(), cursor=None, has_more=False)

    def test_a_checkpoint_survives_a_round_trip_through_json(self):
        page = PullPage(
            items=(item(),),
            cursor={"after": "abc", "watermark_ms": 1767609805000, "latest": ""},
            has_more=True,
        )
        self.assertEqual(page.cursor["watermark_ms"], 1767609805000)
        self.assertIs(page.has_more, True)


class ProviderErrorTest(unittest.TestCase):
    def test_the_code_is_the_contract_and_the_sentence_is_for_a_person(self):
        error = ProviderError("rate_limited", "Slack rate limited this read.", status=429)
        self.assertEqual(error.code, "rate_limited")
        self.assertEqual(error.sentence, ERROR_CODES["rate_limited"])
        self.assertEqual(error.status, 429)

    def test_a_credential_in_the_detail_is_stripped_before_it_is_stored(self):
        error = ProviderError(
            "token_invalid",
            "Authorization: Bearer xoxb-0000-secret\nrequest rejected",
            status=401,
        )
        self.assertNotIn("xoxb-", str(error))
        self.assertNotIn("xoxb-", error.detail)
        self.assertIn("request rejected", error.detail)

    def test_redact_keeps_ordinary_words(self):
        self.assertEqual(redact("Paste the channel ID."), "Paste the channel ID.")

    def test_an_unknown_code_still_has_a_sentence(self):
        self.assertEqual(
            ProviderError("something_new").sentence,
            ERROR_CODES["provider_unavailable"],
        )


class CursorTest(unittest.TestCase):
    def test_a_first_read_has_no_checkpoint(self):
        self.assertEqual(coerce_cursor(None), {})
        self.assertEqual(coerce_cursor({}), {})

    def test_a_non_mapping_checkpoint_is_refused_not_treated_as_empty(self):
        with self.assertRaises(ProviderError) as caught:
            coerce_cursor(["after", "abc"])
        self.assertEqual(caught.exception.code, "cursor_invalid")


class DispatchTest(unittest.TestCase):
    def test_the_three_agreed_providers_are_registered(self):
        self.assertEqual(provider_names(), ("github", "hubspot", "slack"))
        for module in PROVIDERS.values():
            self.assertTrue(callable(module.validate_locator))
            self.assertTrue(callable(module.pull_page))

    def test_an_unknown_provider_is_a_typed_refusal(self):
        with self.assertRaises(ProviderError) as caught:
            validate_locator("jira", "ABC-1")
        self.assertEqual(caught.exception.code, "provider_unknown")
        with self.assertRaises(ProviderError):
            pull_page("jira", "ABC-1", "token", {})

    def test_validate_locator_normalises_without_a_request(self):
        self.assertEqual(validate_locator("slack", "  C0123ABCDEF  "), "C0123ABCDEF")
        self.assertEqual(validate_locator("hubspot", " 6264519 "), "6264519")
        self.assertEqual(validate_locator("github", "River/Binah"), "river/binah")

    def test_dispatch_reaches_a_provider_with_the_injected_transport(self):
        from connected_sources.providers.tests.fakes import FakeTransport, json_response

        fake = FakeTransport(
            json_response({"full_name": "acme/widgets", "private": False}),
            json_response([]),
        )
        page = pull_page("github", "acme/widgets", "", {}, transport=fake)
        self.assertEqual(page.items, ())
        self.assertEqual(len(fake.requests), 2)

    def test_a_lower_case_token_is_answered_with_the_shape_not_guessed_at(self):
        with self.assertRaises(ProviderError) as caught:
            validate_locator("slack", "general")
        self.assertEqual(caught.exception.code, "locator_invalid")


if __name__ == "__main__":
    unittest.main()
