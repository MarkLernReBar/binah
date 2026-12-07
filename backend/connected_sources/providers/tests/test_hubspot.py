"""The HubSpot adapter: one pipeline, forward in modification time, honest walks.

The regression this file exists for: a walk that spans pages must keep the lower
bound it STARTED with — including the absence of one — because HubSpot's
``after`` token belongs to the query that produced it. Re-sending ``after`` with
a freshly advanced ``GTE`` watermark is a different query, and ordinary deals
between the two bounds were skipped with no error. Every chronological walk below
therefore asserts the full set of ids AND the exact filters/after of each request.
"""

from __future__ import annotations

import unittest

from connected_sources.providers import ProviderError
from connected_sources.providers.hubspot import (
    REWIND_MS,
    WALK_RESULT_CAP,
    pull_page,
    record_url,
    validate_locator,
)
from connected_sources.providers.tests.fakes import FakeTransport, header, json_response, text_response

PIPELINE = "6264519"
PORTAL = "12345"
PIPELINES = {
    "results": [
        {"id": "default", "label": "Sales Pipeline", "stages": []},
        {"id": PIPELINE, "label": "Renewals", "stages": [{"id": "appointmentscheduled"}]},
    ]
}
MODIFIED_MS = 1767609805000
ACCOUNT_DETAILS = {"portalId": 12345, "uiDomain": "app.hubspot.com", "accountType": "STANDARD"}
ACCOUNT_FORBIDDEN = {
    "status": "error",
    "category": "MISSING_SCOPES",
    "message": "This app hasn't been granted the oauth scope.",
}


def deal(record_id="987", modified=MODIFIED_MS, **properties):
    values = {
        "dealname": f"Acme renewal {record_id}",
        "dealstage": "appointmentscheduled",
        "pipeline": PIPELINE,
        "amount": "12000",
        "closedate": "2026-02-01",
        "hs_lastmodifieddate": str(modified),
    }
    values.update(properties)
    return {"id": record_id, "properties": values}


def search(*results, next_after=""):
    payload = {"results": list(results), "total": len(results)}
    if next_after:
        payload["paging"] = {"next": {"after": next_after, "link": "https://api.hubapi.com/x"}}
    return payload


def transport(*responses) -> FakeTransport:
    return FakeTransport(*responses)


def gte_filter(body):
    return [
        f
        for f in body["filterGroups"][0]["filters"]
        if f["propertyName"] == "hs_lastmodifieddate"
    ]


class ValidateLocatorTest(unittest.TestCase):
    def test_pipeline_ids_are_kept_as_they_are(self):
        self.assertEqual(validate_locator("6264519"), "6264519")
        self.assertEqual(validate_locator(" default "), "default")
        self.assertEqual(validate_locator("61-w_q"), "61-w_q")

    def test_a_portal_prefix_is_kept_and_normalised(self):
        self.assertEqual(validate_locator("12345/6264519"), f"{PORTAL}/{PIPELINE}")
        self.assertEqual(validate_locator(" 12345 / 6264519 "), f"{PORTAL}/{PIPELINE}")

    def test_a_link_or_a_blank_is_refused(self):
        for locator in ("", "   "):
            with self.assertRaises(ProviderError) as caught:
                validate_locator(locator)
            self.assertEqual(caught.exception.code, "locator_invalid")
        for locator in ("https://app.hubspot.com/pipeline/1", "https://app.hubspot.com/contacts/1"):
            with self.assertRaises(ProviderError) as caught:
                validate_locator(locator)
            self.assertEqual(caught.exception.code, "locator_unsupported")

    def test_a_malformed_pipeline_or_portal_is_refused(self):
        for locator in ("sales/pipeline/x", "notaport al/1", "1 2/3", "/6264519", "6264519/"):
            with self.assertRaises(ProviderError) as caught:
                validate_locator(locator)
            self.assertEqual(caught.exception.code, "locator_invalid")


class FirstReadTest(unittest.TestCase):
    def test_deals_become_items_scoped_to_the_pipeline(self):
        fake = transport(
            json_response(PIPELINES),
            json_response(ACCOUNT_DETAILS),
            json_response(search(deal())),
        )
        page = pull_page(PIPELINE, "pat-na1-secret", {}, transport=fake)

        pipeline_request, account_request, search_request = fake.requests
        self.assertEqual(pipeline_request["url"], "https://api.hubapi.com/crm/v3/pipelines/deals")
        self.assertEqual(
            account_request["url"], "https://api.hubapi.com/account-info/2026-09/details"
        )
        self.assertEqual(
            search_request["url"], "https://api.hubapi.com/crm/v3/objects/0-3/search"
        )
        self.assertEqual(header(search_request, "authorization"), "Bearer pat-na1-secret")
        self.assertNotIn("pat-na1-secret", str(search_request["body"]))

        body = search_request["body"]
        filters = body["filterGroups"][0]["filters"]
        self.assertIn(
            {"propertyName": "pipeline", "operator": "EQ", "value": PIPELINE}, filters
        )
        # A first read has no lower bound at all: no GTE filter is invented.
        self.assertEqual(gte_filter(body), [])
        self.assertEqual(len(body["filterGroups"]), 1)
        self.assertEqual(
            body["sorts"],
            [{"propertyName": "hs_lastmodifieddate", "direction": "ASCENDING"}],
        )
        self.assertIn("dealstage", body["properties"])
        self.assertEqual(body["limit"], 100)

        self.assertFalse(page.has_more)
        self.assertEqual(len(page.items), 1)
        item = page.items[0]
        self.assertEqual(item.external_id, "987")
        self.assertEqual(item.title, "Acme renewal 987")
        self.assertIn("Stage: appointmentscheduled", item.text)
        self.assertEqual(item.changed_at.isoformat(), "2026-01-05T10:43:25+00:00")
        # The committed bound keeps a rewind band so a record written into the
        # already-read band during the walk is picked up by the next run.
        self.assertEqual(page.cursor["watermark_ms"], MODIFIED_MS - REWIND_MS)
        self.assertEqual(page.cursor["after"], "")
        self.assertFalse(page.cursor["floor_set"])

    def test_the_citation_opens_the_deal_in_the_verified_portal(self):
        fake = transport(
            json_response(PIPELINES), json_response(ACCOUNT_DETAILS), json_response(search(deal()))
        )
        page = pull_page(PIPELINE, "pat-na1", {}, transport=fake)
        self.assertEqual(
            page.items[0].url, f"https://app.hubspot.com/contacts/{PORTAL}/record/0-3/987"
        )
        self.assertEqual(page.cursor["portal_id"], PORTAL)

    def test_a_credential_without_account_info_uses_the_record_api_url(self):
        """No portal is invented when the account cannot be read."""

        fake = transport(
            json_response(PIPELINES),
            json_response(ACCOUNT_FORBIDDEN, status=403),
            json_response(search(deal())),
        )
        page = pull_page(PIPELINE, "pat-na1", {}, transport=fake)
        self.assertEqual(page.items[0].url, "https://api.hubapi.com/crm/v3/objects/0-3/987")
        self.assertEqual(page.cursor["portal_id"], "")

    def test_a_declared_portal_is_used_without_account_info(self):
        fake = transport(
            json_response(PIPELINES),
            json_response(ACCOUNT_FORBIDDEN, status=403),
            json_response(search(deal())),
        )
        page = pull_page(f"{PORTAL}/{PIPELINE}", "pat-na1", {}, transport=fake)
        self.assertEqual(
            page.items[0].url, f"https://app.hubspot.com/contacts/{PORTAL}/record/0-3/987"
        )
        self.assertEqual(page.cursor["portal_id"], PORTAL)

    def test_a_declared_portal_that_disagrees_with_the_account_is_refused(self):
        fake = transport(json_response(PIPELINES), json_response(ACCOUNT_DETAILS))
        with self.assertRaises(ProviderError) as caught:
            pull_page(f"99999/{PIPELINE}", "pat-na1", {}, transport=fake)
        self.assertEqual(caught.exception.code, "locator_not_found")
        self.assertEqual(len(fake.requests), 2)

    def test_the_provider_url_is_kept_when_it_publishes_one(self):
        record = deal()
        record["url"] = "https://app.hubspot.com/contacts/1/record/0-3/987"
        fake = transport(
            json_response(PIPELINES), json_response(ACCOUNT_DETAILS), json_response(search(record))
        )
        page = pull_page(PIPELINE, "pat-na1", {}, transport=fake)
        self.assertEqual(page.items[0].url, record["url"])

    def test_the_update_time_is_read_from_updated_at_when_the_property_is_absent(self):
        record = deal()
        del record["properties"]["hs_lastmodifieddate"]
        record["updatedAt"] = "2026-01-05T10:43:25Z"
        fake = transport(
            json_response(PIPELINES), json_response(ACCOUNT_DETAILS), json_response(search(record))
        )
        page = pull_page(PIPELINE, "pat-na1", {}, transport=fake)
        self.assertEqual(page.items[0].changed_at.isoformat(), "2026-01-05T10:43:25+00:00")
        self.assertEqual(page.cursor["watermark_ms"], MODIFIED_MS - REWIND_MS)

    def test_an_iso_lastmodifieddate_is_read_as_the_providers_own_time(self):
        record = deal(hs_lastmodifieddate="2026-01-05T10:43:25.333Z")
        fake = transport(
            json_response(PIPELINES), json_response(ACCOUNT_DETAILS), json_response(search(record))
        )
        page = pull_page(PIPELINE, "pat-na1", {}, transport=fake)
        self.assertEqual(page.items[0].changed_at.isoformat(), "2026-01-05T10:43:25.333000+00:00")

    def test_a_deal_with_no_time_at_all_is_a_provider_shape_fault(self):
        record = deal()
        del record["properties"]["hs_lastmodifieddate"]
        fake = transport(
            json_response(PIPELINES), json_response(ACCOUNT_DETAILS), json_response(search(record))
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page(PIPELINE, "pat-na1", {}, transport=fake)
        self.assertEqual(caught.exception.code, "response_invalid")

    def test_a_locator_that_is_not_a_pipeline_in_this_portal_is_refused(self):
        fake = transport(json_response(PIPELINES))
        with self.assertRaises(ProviderError) as caught:
            pull_page("999999", "pat-na1", {}, transport=fake)
        self.assertEqual(caught.exception.code, "locator_not_found")
        self.assertEqual(len(fake.requests), 1)


class ChronologicalWalkTest(unittest.TestCase):
    """Three real-shaped pages with distinct times: every id, every request."""

    def _walk(self, first_cursor=None):
        # Page 1: two deals, provider says there is a next page.
        first = transport(
            json_response(PIPELINES),
            json_response(ACCOUNT_DETAILS),
            json_response(
                search(deal("101", 1767600000000), deal("102", 1767600100000), next_after="P2")
            ),
        )
        page1 = pull_page(PIPELINE, "pat-na1", first_cursor, transport=first)
        # Page 2: two more deals, still more to come.
        second = transport(
            json_response(PIPELINES),
            json_response(search(deal("103", 1767600200000), deal("104", 1767600300000), next_after="P3")),
        )
        page2 = pull_page(PIPELINE, "pat-na1", page1.cursor, transport=second)
        # Page 3: the last two.
        third = transport(
            json_response(PIPELINES),
            json_response(search(deal("105", 1767600400000), deal("106", 1767600500000))),
        )
        page3 = pull_page(PIPELINE, "pat-na1", page2.cursor, transport=third)
        return (page1, first), (page2, second), (page3, third)

    def test_an_unbounded_walk_stays_unbounded_and_reads_every_id(self):
        (page1, first), (page2, second), (page3, third) = self._walk()

        ids = [item.external_id for page in (page1, page2, page3) for item in page.items]
        self.assertEqual(ids, ["101", "102", "103", "104", "105", "106"])

        # The walk's first request has no lower bound; this is the defect's root.
        first_body = first.requests[2]["body"]
        self.assertEqual(gte_filter(first_body), [])
        self.assertNotIn("after", first_body)

        # Both continuation requests keep NO lower bound and carry the token
        # that belongs to that same query.
        for fake, token in ((second, "P2"), (third, "P3")):
            body = fake.requests[1]["body"]
            self.assertEqual(gte_filter(body), [])
            self.assertEqual(body["after"], token)
        # An unfinished walk records its (absent) floor; a finished one clears it.
        self.assertTrue(page2.cursor["floor_set"])
        self.assertIsNone(page2.cursor["floor_ms"])

        self.assertFalse(page1.has_more is False)
        self.assertTrue(page2.has_more)
        self.assertFalse(page3.has_more)
        self.assertEqual(third.requests[1]["body"].get("after"), "P3")
        # Completing the walk commits the newest time read, minus the rewind.
        self.assertEqual(page3.cursor["watermark_ms"], 1767600500000 - REWIND_MS)
        self.assertFalse(page3.cursor["floor_set"])

    def test_a_bounded_walk_keeps_the_same_lower_bound_on_every_page(self):
        # A second run, resuming from the committed watermark of the first walk.
        watermark = 1767600000000
        cursor = {"watermark_ms": watermark, "floor_ms": None, "floor_set": False, "after": ""}
        first = transport(
            json_response(PIPELINES),
            json_response(ACCOUNT_DETAILS),
            json_response(search(deal("201", 1767600500000), next_after="P2")),
        )
        page1 = pull_page(PIPELINE, "pat-na1", cursor, transport=first)
        second = transport(
            json_response(PIPELINES),
            json_response(search(deal("202", 1767600600000))),
        )
        page2 = pull_page(PIPELINE, "pat-na1", page1.cursor, transport=second)

        bounds = {
            gte_filter(first.requests[2]["body"])[0]["value"],
            gte_filter(second.requests[1]["body"])[0]["value"],
        }
        # One bound for the whole walk: page 2 did NOT narrow it to page 1's
        # newest record, which is what skipped records between the two.
        self.assertEqual(bounds, {str(watermark)})
        self.assertEqual(
            [item.external_id for item in page1.items + page2.items], ["201", "202"]
        )
        self.assertEqual(page2.cursor["watermark_ms"], 1767600600000 - REWIND_MS)

    def test_the_committed_bound_covers_a_boundary_tie_across_pages(self):
        tie = 1767600900000
        first = transport(
            json_response(PIPELINES),
            json_response(ACCOUNT_DETAILS),
            json_response(search(deal("301", tie), next_after="P2")),
        )
        page1 = pull_page(PIPELINE, "pat-na1", {}, transport=first)
        second = transport(
            json_response(PIPELINES), json_response(search(deal("302", tie)))
        )
        page2 = pull_page(PIPELINE, "pat-na1", page1.cursor, transport=second)
        self.assertEqual([i.external_id for i in page1.items + page2.items], ["301", "302"])
        # The next run's bound is at or before the tie, so both are re-delivered
        # rather than dropped when the provider orders ties differently.
        self.assertLessEqual(page2.cursor["watermark_ms"], tie)

        following = transport(json_response(PIPELINES), json_response(search()))
        pull_page(PIPELINE, "pat-na1", page2.cursor, transport=following)
        bound = int(gte_filter(following.requests[1]["body"])[0]["value"])
        self.assertLessEqual(bound, tie)


class ResultCapTest(unittest.TestCase):
    def test_a_walk_that_reaches_the_query_cap_restarts_instead_of_paging_past_it(self):
        cursor = {
            "portal_id": PORTAL,
            "watermark_ms": 1,
            "floor_ms": 1,
            "floor_set": True,
            "after": "P9",
            "walk_results": WALK_RESULT_CAP - 1,
        }
        fake = transport(
            json_response(PIPELINES),
            json_response(search(deal("401", 1767601000000), deal("402", 1767601100000), next_after="P10")),
        )
        page = pull_page(PIPELINE, "pat-na1", cursor, transport=fake)
        # The over-cap request was never sent.
        self.assertEqual(len(fake.requests), 2)
        self.assertTrue(page.has_more)
        self.assertEqual(page.cursor["after"], "")
        self.assertEqual(page.cursor["walk_results"], 0)
        # The restart floor is the newest time read: everything up to it was read
        # in ascending order, so nothing between pages is skipped.
        self.assertEqual(page.cursor["floor_ms"], 1767601100000)
        self.assertEqual(page.cursor["watermark_ms"], 1767601100000 - REWIND_MS)

        following = transport(json_response(PIPELINES), json_response(search()))
        pull_page(PIPELINE, "pat-na1", page.cursor, transport=following)
        body = following.requests[1]["body"]
        self.assertEqual(gte_filter(body)[0]["value"], str(1767601100000))
        self.assertNotIn("after", body)

    def test_the_providers_own_cap_refusal_is_reported_as_an_expired_walk(self):
        fake = transport(
            json_response(PIPELINES),
            json_response(ACCOUNT_DETAILS),
            json_response(
                {
                    "status": "error",
                    "category": "VALIDATION_ERROR",
                    "message": "You can only get up to 10,000 results.",
                },
                status=400,
            ),
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page(PIPELINE, "pat-na1", {}, transport=fake)
        self.assertEqual(caught.exception.code, "cursor_expired")


class RefusalTest(unittest.TestCase):
    def test_without_a_credential_nothing_is_sent(self):
        fake = transport()
        with self.assertRaises(ProviderError) as caught:
            pull_page(PIPELINE, "", {}, transport=fake)
        self.assertEqual(caught.exception.code, "token_missing")
        self.assertEqual(fake.requests, [])

    def test_rate_limiting_carries_the_documented_wait(self):
        fake = transport(
            json_response(
                {"status": "error", "category": "RATE_LIMIT", "message": "slow down"},
                status=429,
                headers={"retry-after": "9"},
            )
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page(PIPELINE, "pat-na1", {}, transport=fake)
        self.assertEqual(caught.exception.code, "rate_limited")
        self.assertEqual(caught.exception.retry_after, 9.0)

    def test_an_expired_credential_is_token_expired(self):
        fake = transport(
            json_response(
                {"status": "error", "category": "EXPIRED_AUTHENTICATION", "message": "expired"},
                status=401,
            )
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page(PIPELINE, "pat-na1-secret", {}, transport=fake)
        self.assertEqual(caught.exception.code, "token_expired")
        self.assertNotIn("pat-na1-secret", str(caught.exception))

    def test_a_rejected_credential_is_token_invalid(self):
        fake = transport(
            json_response(
                {"status": "error", "category": "INVALID_AUTHENTICATION", "message": "bad"},
                status=401,
            )
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page(PIPELINE, "pat-na1", {}, transport=fake)
        self.assertEqual(caught.exception.code, "token_invalid")

    def test_a_missing_scope_is_its_own_code(self):
        fake = transport(
            json_response(
                {"status": "error", "category": "MISSING_SCOPES", "message": "scope"},
                status=403,
            )
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page(PIPELINE, "pat-na1", {}, transport=fake)
        self.assertEqual(caught.exception.code, "insufficient_scope")

    def test_a_search_the_provider_rejects_is_invalid_request(self):
        fake = transport(
            json_response(PIPELINES),
            json_response(ACCOUNT_DETAILS),
            json_response(
                {"status": "error", "category": "VALIDATION_ERROR", "message": "bad filter"},
                status=400,
            ),
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page(PIPELINE, "pat-na1", {}, transport=fake)
        self.assertEqual(caught.exception.code, "invalid_request")

    def test_a_non_json_error_body_is_still_typed(self):
        fake = transport(text_response("<html>gateway</html>", status=502))
        with self.assertRaises(ProviderError) as caught:
            pull_page(PIPELINE, "pat-na1", {}, transport=fake)
        self.assertEqual(caught.exception.code, "provider_unavailable")

    def test_a_malformed_search_body_is_response_invalid(self):
        fake = transport(
            json_response(PIPELINES), json_response(ACCOUNT_DETAILS), json_response({"total": 0})
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page(PIPELINE, "pat-na1", {}, transport=fake)
        self.assertEqual(caught.exception.code, "response_invalid")


class CursorTest(unittest.TestCase):
    def test_an_unreadable_watermark_is_cursor_invalid(self):
        fake = transport()
        with self.assertRaises(ProviderError) as caught:
            pull_page(PIPELINE, "pat-na1", {"watermark_ms": "yesterday"}, transport=fake)
        self.assertEqual(caught.exception.code, "cursor_invalid")
        self.assertEqual(fake.requests, [])

    def test_a_continuation_without_a_bound_flag_is_cursor_invalid(self):
        fake = transport()
        with self.assertRaises(ProviderError) as caught:
            pull_page(PIPELINE, "pat-na1", {"after": "P2"}, transport=fake)
        self.assertEqual(caught.exception.code, "cursor_invalid")
        self.assertEqual(fake.requests, [])


class RecordUrlTest(unittest.TestCase):
    def test_a_portal_produces_a_real_record_citation(self):
        self.assertEqual(
            record_url("987", PORTAL), f"https://app.hubspot.com/contacts/{PORTAL}/record/0-3/987"
        )

    def test_no_portal_never_invents_one(self):
        self.assertEqual(record_url("987", ""), "https://api.hubapi.com/crm/v3/objects/0-3/987")


if __name__ == "__main__":
    unittest.main()
