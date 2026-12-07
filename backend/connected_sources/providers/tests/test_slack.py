"""The Slack adapter: public channels, newest-first, watermark and refusals."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from connected_sources.providers import ProviderError
from connected_sources.providers.slack import pull_page, validate_locator
from connected_sources.providers.tests.fakes import FakeTransport, header, json_response

CHANNEL = "C0123ABCDEF"
WORKSPACE = {"ok": True, "url": "https://acme.slack.com/", "team_id": "T0123", "user": "bot"}
#: The affirmative metadata a public, unshared channel answers with. Every field
#: is present and false-or-true as documented: a missing field must NOT be read
#: as "fine", so the fixtures carry the whole set explicitly.
PUBLIC_CHANNEL = {
    "id": CHANNEL,
    "name": "capacity",
    "is_channel": True,
    "is_private": False,
    "is_im": False,
    "is_mpim": False,
    "is_group": False,
    "is_ext_shared": False,
    "is_org_shared": False,
    "is_pending_ext_shared": False,
    "is_shared": False,
    "is_member": True,
}
PUBLIC_INFO = {"ok": True, "channel": dict(PUBLIC_CHANNEL)}


def channel_info(**overrides):
    """A conversations.info answer with fields changed or removed (``None``)."""

    info = dict(PUBLIC_CHANNEL)
    for key, value in overrides.items():
        if value is None:
            info.pop(key, None)
        else:
            info[key] = value
    return {"ok": True, "channel": info}


def history(*messages, has_more=False, next_cursor=""):
    payload = {"ok": True, "messages": list(messages), "has_more": has_more, "pin_count": 0}
    if next_cursor:
        payload["response_metadata"] = {"next_cursor": next_cursor}
    return payload


def message(ts, text, **overrides):
    values = {"type": "message", "user": "U0123", "text": text, "ts": ts}
    values.update(overrides)
    return values


def transport(*responses) -> FakeTransport:
    return FakeTransport(*responses)


class ValidateLocatorTest(unittest.TestCase):
    def test_a_channel_id_is_kept_and_upper_cased(self):
        self.assertEqual(validate_locator("C0123ABCDEF"), CHANNEL)
        self.assertEqual(validate_locator("  #C0123ABCDEF  "), CHANNEL)
        self.assertEqual(validate_locator("C0LANE9Q1"), "C0LANE9Q1")

    def test_an_archives_link_is_reduced_to_its_channel(self):
        self.assertEqual(
            validate_locator("https://acme.slack.com/archives/C0123ABCDEF/p1767609805000100"),
            CHANNEL,
        )

    def test_a_direct_message_or_private_group_is_refused_as_not_public(self):
        for locator in ("D0123ABCDEF", "G0123ABCDEF"):
            with self.assertRaises(ProviderError) as caught:
                validate_locator(locator)
            self.assertEqual(caught.exception.code, "locator_not_public")

    def test_a_channel_name_or_blank_is_refused_as_malformed(self):
        for locator in ("general", "#general", "", "   ", "C12", "c0123abcdef"):
            with self.assertRaises(ProviderError) as caught:
                validate_locator(locator)
            self.assertEqual(caught.exception.code, "locator_invalid")


class FirstReadTest(unittest.TestCase):
    def test_newest_messages_become_items_with_identity_time_and_link(self):
        fake = transport(
            json_response(WORKSPACE),
            json_response(PUBLIC_INFO),
            json_response(
                history(
                    message("1767609900.000200", "Capacity is four over target"),
                    message(
                        "1767609800.000100",
                        "  Reopened after the review  ",
                        edited={"user": "U9", "ts": "1767609950.000000"},
                    ),
                )
            ),
        )

        page = pull_page(CHANNEL, "xoxb-test", {}, transport=fake)

        self.assertFalse(page.has_more)
        self.assertEqual(len(page.items), 2)
        first, second = page.items
        self.assertEqual(first.external_id, f"{CHANNEL}:1767609900.000200")
        self.assertEqual(first.title, "Capacity is four over target")
        self.assertEqual(
            first.url, "https://acme.slack.com/archives/C0123ABCDEF/p1767609900000200"
        )
        # The provider's own time, and the edit time when the message was edited.
        self.assertEqual(first.changed_at, datetime.fromtimestamp(1767609900.0002, tz=timezone.utc))
        self.assertEqual(second.changed_at, datetime.fromtimestamp(1767609950, tz=timezone.utc))
        self.assertEqual(second.title, "Reopened after the review")

    def test_the_watermark_is_the_newest_timestamp_and_the_next_read_starts_there(self):
        fake = transport(
            json_response(WORKSPACE),
            json_response(PUBLIC_INFO),
            json_response(history(message("1767609900.000200", "first"))),
        )
        page = pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual(page.cursor["latest"], "1767609900.000200")
        self.assertEqual(page.cursor["next"], "")

        following = transport(
            json_response(WORKSPACE),
            json_response(PUBLIC_INFO),
            json_response(history()),
        )
        pull_page(CHANNEL, "xoxb-test", page.cursor, transport=following)
        params = following.requests[2]["params"]
        self.assertEqual(params["oldest"], "1767609900.000200")
        self.assertNotIn("cursor", params)

    def test_the_token_travels_only_in_the_authorization_header(self):
        fake = transport(
            json_response(WORKSPACE),
            json_response(PUBLIC_INFO),
            json_response(history()),
        )
        pull_page(CHANNEL, "xoxb-secret-value", {}, transport=fake)
        for request in fake.requests:
            self.assertEqual(header(request, "authorization"), "Bearer xoxb-secret-value")
            self.assertNotIn("xoxb-secret-value", request["url"])
            self.assertNotIn("xoxb-secret-value", str(request["params"]))
            self.assertNotIn("xoxb-secret-value", str(request["form"]))


class PaginationTest(unittest.TestCase):
    def test_an_unfinished_walk_carries_the_cursor_and_keeps_its_floor(self):
        fake = transport(
            json_response(WORKSPACE),
            json_response(PUBLIC_INFO),
            json_response(
                history(
                    message("1767609500.000100", "older"),
                    has_more=True,
                    next_cursor="dGVhbTpD",
                )
            ),
        )
        page = pull_page(CHANNEL, "xoxb-test", {"latest": "1767609900.000200"}, transport=fake)
        self.assertTrue(page.has_more)
        self.assertEqual(page.cursor["next"], "dGVhbTpD")
        # The walk's floor is the LOWEST timestamp delivered so far: everything
        # above it has been read, so it is the point the walk may not narrow past.
        self.assertEqual(page.cursor["walk"], "1767609500.000100")
        self.assertEqual(page.cursor["latest"], "1767609900.000200")

        following = transport(
            json_response(WORKSPACE),
            json_response(PUBLIC_INFO),
            json_response(history(message("1767609400.000100", "oldest"))),
        )
        finished = pull_page(CHANNEL, "xoxb-test", page.cursor, transport=following)
        params = following.requests[2]["params"]
        self.assertEqual(params["cursor"], "dGVhbTpD")
        self.assertEqual(params["oldest"], "1767609500.000100")
        self.assertFalse(finished.has_more)
        self.assertEqual(finished.cursor["next"], "")
        # A finished walk clears its floor, so the next run starts at the watermark.
        self.assertEqual(finished.cursor["walk"], "")

    def test_has_more_without_a_cursor_is_a_refusal_never_a_finished_read(self):
        """The tail-loss defect: this used to report a complete, empty continuation."""

        fake = transport(
            json_response(WORKSPACE),
            json_response(PUBLIC_INFO),
            json_response(history(message("1767609900.000200", "x"), has_more=True)),
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual(caught.exception.code, "response_invalid")
        self.assertIn("incomplete", str(caught.exception))

    def test_a_non_boolean_has_more_is_a_refusal(self):
        fake = transport(
            json_response(WORKSPACE),
            json_response(PUBLIC_INFO),
            json_response({"ok": True, "messages": [], "has_more": "yes"}),
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual(caught.exception.code, "response_invalid")

    def test_a_multi_page_walk_reads_every_message_newest_first(self):
        first = transport(
            json_response(WORKSPACE),
            json_response(PUBLIC_INFO),
            json_response(
                history(
                    message("1767609900.000200", "newest"),
                    message("1767609800.000100", "second"),
                    has_more=True,
                    next_cursor="CUR2",
                )
            ),
        )
        page1 = pull_page(CHANNEL, "xoxb-test", {}, transport=first)
        second = transport(
            json_response(WORKSPACE),
            json_response(PUBLIC_INFO),
            json_response(
                history(
                    message("1767609700.000100", "third"),
                    message("1767609600.000100", "oldest"),
                )
            ),
        )
        page2 = pull_page(CHANNEL, "xoxb-test", page1.cursor, transport=second)
        ids = [item.external_id for item in page1.items + page2.items]
        self.assertEqual(
            ids,
            [
                f"{CHANNEL}:1767609900.000200",
                f"{CHANNEL}:1767609800.000100",
                f"{CHANNEL}:1767609700.000100",
                f"{CHANNEL}:1767609600.000100",
            ],
        )
        # The walk kept its floor and passed Slack's cursor back verbatim.
        self.assertEqual(second.requests[2]["params"]["cursor"], "CUR2")
        self.assertEqual(second.requests[2]["params"]["oldest"], "1767609800.000100")
        self.assertFalse(page2.has_more)
        self.assertEqual(page2.cursor["latest"], "1767609900.000200")


class ContentTest(unittest.TestCase):
    def test_channel_events_and_empty_messages_are_not_material(self):
        fake = transport(
            json_response(WORKSPACE),
            json_response(PUBLIC_INFO),
            json_response(
                history(
                    message("1767609900.000200", "joined", subtype="channel_join"),
                    message("1767609900.000100", ""),
                    message("1767609800.000100", "Real content"),
                )
            ),
        )
        page = pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual([item.text for item in page.items], ["Real content"])

    def test_a_bot_attachment_supplies_the_text_when_the_message_has_none(self):
        fake = transport(
            json_response(WORKSPACE),
            json_response(PUBLIC_INFO),
            json_response(
                history(
                    message(
                        "1767609900.000200",
                        "",
                        subtype="bot_message",
                        attachments=[{"fallback": "Deploy finished: api-42"}],
                    )
                )
            ),
        )
        page = pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual(page.items[0].text, "Deploy finished: api-42")

    def test_a_share_with_no_text_still_carries_its_file(self):
        fake = transport(
            json_response(WORKSPACE),
            json_response(PUBLIC_INFO),
            json_response(
                history(
                    message(
                        "1767609900.000200",
                        "",
                        files=[{"title": "Q3 capacity.csv"}],
                    )
                )
            ),
        )
        page = pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual(page.items[0].text, "[file] Q3 capacity.csv")

    def test_an_empty_page_is_an_empty_page_and_keeps_the_watermark(self):
        fake = transport(
            json_response(WORKSPACE),
            json_response(PUBLIC_INFO),
            json_response(history()),
        )
        page = pull_page(CHANNEL, "xoxb-test", {"latest": "1767609900.000200"}, transport=fake)
        self.assertEqual(page.items, ())
        self.assertFalse(page.has_more)
        self.assertEqual(page.cursor["latest"], "1767609900.000200")


class RefusalTest(unittest.TestCase):
    def test_a_private_channel_is_refused_before_its_history_is_read(self):
        fake = transport(
            json_response(WORKSPACE),
            json_response(
                {
                    "ok": True,
                    "channel": {"id": CHANNEL, "is_channel": True, "is_private": True},
                }
            ),
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual(caught.exception.code, "locator_not_public")
        self.assertEqual(fake.remaining, 0)
        self.assertEqual(len(fake.requests), 2)

    def test_a_channel_that_turned_out_to_be_a_dm_is_unsupported(self):
        fake = transport(
            json_response(WORKSPACE),
            json_response({"ok": True, "channel": {"id": CHANNEL, "is_im": True}}),
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual(caught.exception.code, "locator_unsupported")

    def test_rate_limiting_carries_the_documented_wait(self):
        fake = transport(
            json_response({"ok": False, "error": "ratelimited"}, status=429,
                          headers={"retry-after": "42"}),
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual(caught.exception.code, "rate_limited")
        self.assertEqual(caught.exception.retry_after, 42.0)

    def test_a_dead_token_is_token_expired_and_says_nothing_about_the_token(self):
        fake = transport(json_response({"ok": False, "error": "token_expired"}))
        with self.assertRaises(ProviderError) as caught:
            pull_page(CHANNEL, "xoxb-secret-value", {}, transport=fake)
        self.assertEqual(caught.exception.code, "token_expired")
        self.assertNotIn("xoxb-secret-value", str(caught.exception))

    def test_a_missing_scope_is_its_own_code(self):
        fake = transport(json_response({"ok": False, "error": "missing_scope"}))
        with self.assertRaises(ProviderError) as caught:
            pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual(caught.exception.code, "insufficient_scope")

    def test_a_stale_page_cursor_is_cursor_expired(self):
        fake = transport(
            json_response(WORKSPACE),
            json_response(PUBLIC_INFO),
            json_response({"ok": False, "error": "invalid_cursor"}),
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual(caught.exception.code, "cursor_expired")

    def test_a_missing_channel_is_locator_not_found(self):
        fake = transport(
            json_response(WORKSPACE),
            json_response({"ok": False, "error": "channel_not_found"}),
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual(caught.exception.code, "locator_not_found")

    def test_without_a_credential_nothing_is_sent(self):
        fake = transport()
        with self.assertRaises(ProviderError) as caught:
            pull_page(CHANNEL, "   ", {}, transport=fake)
        self.assertEqual(caught.exception.code, "token_missing")
        self.assertEqual(fake.requests, [])

    def test_an_unexpected_body_is_response_invalid_not_an_empty_page(self):
        fake = transport(
            json_response(WORKSPACE),
            json_response(PUBLIC_INFO),
            json_response({"ok": True}),
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual(caught.exception.code, "response_invalid")


class ChannelAclTest(unittest.TestCase):
    """The ACL is affirmative: only the channel's own metadata can allow a read."""

    def test_a_channel_missing_any_sharing_field_is_refused(self):
        for field in ("is_ext_shared", "is_org_shared", "is_pending_ext_shared", "is_shared"):
            fake = transport(json_response(WORKSPACE), json_response(channel_info(**{field: None})))
            with self.assertRaises(ProviderError) as caught:
                pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
            self.assertEqual(caught.exception.code, "locator_not_public", field)
            self.assertEqual(len(fake.requests), 2, field)

    def test_a_channel_shared_with_another_workspace_is_refused(self):
        for field in ("is_ext_shared", "is_org_shared", "is_pending_ext_shared", "is_shared"):
            fake = transport(json_response(WORKSPACE), json_response(channel_info(**{field: True})))
            with self.assertRaises(ProviderError) as caught:
                pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
            self.assertEqual(caught.exception.code, "locator_not_public", field)

    def test_a_non_boolean_sharing_field_proves_nothing(self):
        fake = transport(json_response(WORKSPACE), json_response(channel_info(is_ext_shared="false")))
        with self.assertRaises(ProviderError) as caught:
            pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual(caught.exception.code, "locator_not_public")

    def test_a_private_group_is_refused(self):
        fake = transport(json_response(WORKSPACE), json_response(channel_info(is_group=True)))
        with self.assertRaises(ProviderError) as caught:
            pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual(caught.exception.code, "locator_not_public")

    def test_a_channel_the_app_is_not_in_is_not_member_before_history(self):
        fake = transport(json_response(WORKSPACE), json_response(channel_info(is_member=False)))
        with self.assertRaises(ProviderError) as caught:
            pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual(caught.exception.code, "not_member")
        self.assertEqual(len(fake.requests), 2)

    def test_a_public_unshared_channel_with_its_metadata_is_read(self):
        fake = transport(
            json_response(WORKSPACE),
            json_response(channel_info()),
            json_response(history(message("1767609900.000200", "Capacity is four over target"))),
        )
        page = pull_page(CHANNEL, "xoxb-test", {}, transport=fake)
        self.assertEqual(len(page.items), 1)
        self.assertEqual(fake.requests[2]["url"], "https://slack.com/api/conversations.history")


if __name__ == "__main__":
    unittest.main()
