"""The GitHub adapter: public repos, issues not pull requests, honest walks.

The regression this file exists for: page 1 of a walk was fetched with no
``since``, and page 2 was refetched as a NEW ``since=<watermark>&page=2`` query.
The page offset then addressed a different result set, so ordinary issues between
page 1's newest update and the new bound were skipped with no error. Every
chronological walk below asserts the whole set of ids AND the exact query
parameters of every request, and a page of pull requests must still advance the
watermark.
"""

from __future__ import annotations

import unittest

from connected_sources.providers import ProviderError
from connected_sources.providers.github import WALK_RESULT_CAP, pull_page, validate_locator
from connected_sources.providers.tests.fakes import FakeTransport, header, json_response

REPO = {"full_name": "acme/widgets", "private": False, "html_url": "https://github.com/acme/widgets"}
LINK_NEXT = {
    "link": (
        '<https://api.github.com/repos/acme/widgets/issues?page=2>; rel="next", '
        '<https://api.github.com/repos/acme/widgets/issues?page=1>; rel="prev"'
    )
}


def issue(number=7, *, updated_at="2026-01-05T10:43:25Z", **overrides):
    values = {
        "number": number,
        "title": "Deploy gate blocks the release",
        "body": "The gate needs a retry.",
        "state": "open",
        "updated_at": updated_at,
        "html_url": f"https://github.com/acme/widgets/issues/{number}",
        "labels": [{"name": "bug"}, {"name": "release"}],
    }
    values.update(overrides)
    return values


def transport(*responses) -> FakeTransport:
    return FakeTransport(*responses)


class ValidateLocatorTest(unittest.TestCase):
    def test_owner_and_repo_are_canonical_lower_case(self):
        self.assertEqual(validate_locator("Acme/Widgets"), "acme/widgets")
        self.assertEqual(validate_locator("  acme/widgets  "), "acme/widgets")
        self.assertEqual(validate_locator("acme/widgets.git"), "acme/widgets")
        self.assertEqual(validate_locator("https://github.com/Acme/Widgets"), "acme/widgets")

    def test_a_path_that_is_not_owner_repo_is_refused(self):
        for locator in ("", "acme", "acme/widgets/extra", "acme/../etc", "acme/wid gets"):
            with self.assertRaises(ProviderError) as caught:
                validate_locator(locator)
            self.assertEqual(caught.exception.code, "locator_invalid")


class ReadTest(unittest.TestCase):
    def test_issues_become_items_and_pull_requests_are_dropped(self):
        fake = transport(
            json_response(REPO),
            json_response(
                [
                    issue(7),
                    issue(8, title="Bump the linter", pull_request={"url": "https://x/pulls/8"}),
                ]
            ),
        )
        page = pull_page("acme/widgets", "", {}, transport=fake)

        self.assertEqual(fake.requests[0]["url"], "https://api.github.com/repos/acme/widgets")
        listing = fake.requests[1]
        self.assertEqual(listing["url"], "https://api.github.com/repos/acme/widgets/issues")
        self.assertEqual(
            listing["params"],
            {
                "state": "all",
                "sort": "updated",
                "direction": "asc",
                "per_page": "100",
                "page": "1",
            },
        )
        self.assertEqual(header(listing, "user-agent")[:8], "BinahCon")
        self.assertEqual(header(listing, "x-github-api-version"), "2022-11-28")

        self.assertFalse(page.has_more)
        self.assertEqual(len(page.items), 1)
        item = page.items[0]
        self.assertEqual(item.external_id, "acme/widgets#7")
        self.assertEqual(item.title, "#7 Deploy gate blocks the release")
        self.assertEqual(item.url, "https://github.com/acme/widgets/issues/7")
        self.assertIn("state: open", item.text)
        self.assertIn("labels: bug, release", item.text)
        self.assertIn("The gate needs a retry.", item.text)
        self.assertEqual(item.changed_at.isoformat(), "2026-01-05T10:43:25+00:00")
        self.assertEqual(page.cursor["watermark"], "2026-01-05T10:43:25Z")

    def test_no_credential_means_no_authorization_header(self):
        fake = transport(json_response(REPO), json_response([issue(7)]))
        pull_page("acme/widgets", "", {}, transport=fake)
        for request in fake.requests:
            self.assertEqual(header(request, "authorization"), "")

    def test_a_supplied_credential_travels_in_the_header_only(self):
        fake = transport(json_response(REPO), json_response([issue(7)]))
        pull_page("acme/widgets", "ghp_secret", {}, transport=fake)
        for request in fake.requests:
            self.assertEqual(header(request, "authorization"), "Bearer ghp_secret")
            self.assertNotIn("ghp_secret", request["url"])
            self.assertNotIn("ghp_secret", str(request["params"]))

    def test_a_private_repository_is_refused_before_its_issues_are_listed(self):
        private = dict(REPO, private=True)
        fake = transport(json_response(private))
        with self.assertRaises(ProviderError) as caught:
            pull_page("acme/widgets", "ghp_secret", {}, transport=fake)
        self.assertEqual(caught.exception.code, "locator_not_public")
        self.assertEqual(len(fake.requests), 1)


class ContinuationTest(unittest.TestCase):
    def test_the_next_run_reads_from_just_before_the_watermark(self):
        first = transport(json_response(REPO), json_response([issue(7)]))
        page = pull_page("acme/widgets", "", {}, transport=first)

        following = transport(json_response(REPO), json_response([]))
        pull_page("acme/widgets", "", page.cursor, transport=following)
        self.assertEqual(
            following.requests[1]["params"]["since"], "2026-01-05T10:42:25Z"
        )

    def test_an_empty_page_keeps_the_watermark_it_started_with(self):
        cursor = {"page": 1, "watermark": "2026-01-05T10:43:25Z", "run_bounded": False}
        fake = transport(json_response(REPO), json_response([]))
        page = pull_page("acme/widgets", "", cursor, transport=fake)
        self.assertEqual(page.items, ())
        self.assertEqual(page.cursor["watermark"], "2026-01-05T10:43:25Z")
        self.assertEqual(fake.requests[1]["params"]["since"], "2026-01-05T10:42:25Z")

    def test_an_unreadable_checkpoint_is_cursor_invalid(self):
        fake = transport()
        with self.assertRaises(ProviderError) as caught:
            pull_page("acme/widgets", "", {"page": "two"}, transport=fake)
        self.assertEqual(caught.exception.code, "cursor_invalid")
        self.assertEqual(fake.requests, [])
        with self.assertRaises(ProviderError):
            pull_page("acme/widgets", "", {"watermark": "yesterday"}, transport=transport())

    def test_a_continuation_that_lost_its_bound_flag_is_cursor_invalid(self):
        fake = transport()
        with self.assertRaises(ProviderError) as caught:
            pull_page("acme/widgets", "", {"page": 2}, transport=fake)
        self.assertEqual(caught.exception.code, "cursor_invalid")
        self.assertEqual(fake.requests, [])


class ChronologicalWalkTest(unittest.TestCase):
    """Three real-shaped pages with distinct times: every id, every parameter."""

    PAGES = (
        ((7, "2026-01-05T10:00:00Z"), (8, "2026-01-05T10:10:00Z")),
        ((9, "2026-01-05T10:20:00Z"), (10, "2026-01-05T10:30:00Z")),
        ((11, "2026-01-05T10:40:00Z"), (12, "2026-01-05T10:50:00Z")),
    )

    def _walk(self, cursor=None):
        results = []
        current = cursor
        for index, numbers in enumerate(self.PAGES):
            more = index < len(self.PAGES) - 1
            body = [issue(number, updated_at=stamp) for number, stamp in numbers]
            fake = transport(
                json_response(REPO),
                json_response(body, headers=LINK_NEXT if more else {}),
            )
            page = pull_page("acme/widgets", "", current, transport=fake)
            results.append((page, fake))
            current = page.cursor
        return results

    def test_an_unbounded_walk_stays_unbounded_and_reads_every_id(self):
        walk = self._walk()
        ids = [item.external_id for page, _ in walk for item in page.items]
        self.assertEqual(
            ids,
            [
                "acme/widgets#7",
                "acme/widgets#8",
                "acme/widgets#9",
                "acme/widgets#10",
                "acme/widgets#11",
                "acme/widgets#12",
            ],
        )
        # Page 1 carries no bound; page 2 and page 3 must ALSO carry none. A
        # `since` introduced midway addresses a different result set entirely.
        for _page, fake in walk:
            params = fake.requests[1]["params"]
            self.assertNotIn("since", params)
            self.assertEqual(params["sort"], "updated")
            self.assertEqual(params["direction"], "asc")
        self.assertEqual(
            [fake.requests[1]["params"]["page"] for _page, fake in walk], ["1", "2", "3"]
        )
        self.assertTrue(walk[0][0].has_more)
        self.assertTrue(walk[1][0].has_more)
        self.assertFalse(walk[2][0].has_more)
        # The watermark advanced for every traversed record as the walk moved.
        self.assertEqual(walk[0][0].cursor["watermark"], "2026-01-05T10:10:00Z")
        self.assertEqual(walk[1][0].cursor["watermark"], "2026-01-05T10:30:00Z")
        self.assertEqual(walk[2][0].cursor["watermark"], "2026-01-05T10:50:00Z")
        self.assertFalse(walk[2][0].cursor["run_bounded"])
        self.assertEqual(walk[2][0].cursor["page"], 1)

    def test_a_bounded_walk_keeps_the_same_since_on_every_page(self):
        cursor = {"page": 1, "watermark": "2026-01-05T10:00:00Z", "run_bounded": False}
        # Starting a walk from a watermark is bounded, and the bound is fixed.
        walk = self._walk(cursor)
        bounds = {fake.requests[1]["params"].get("since") for _page, fake in walk}
        self.assertEqual(bounds, {"2026-01-05T09:59:00Z"})
        ids = [item.external_id for page, _ in walk for item in page.items]
        self.assertEqual(len(ids), 6)
        self.assertTrue(walk[0][0].cursor["run_bounded"])

    def test_a_page_of_only_pull_requests_still_advances_the_watermark(self):
        first = transport(
            json_response(REPO),
            json_response(
                [
                    issue(7, updated_at="2026-01-05T10:00:00Z"),
                    issue(
                        8,
                        updated_at="2026-01-05T10:10:00Z",
                        pull_request={"url": "https://x/pulls/8"},
                    ),
                    issue(
                        9,
                        updated_at="2026-01-05T10:20:00Z",
                        pull_request={"url": "https://x/pulls/9"},
                    ),
                ],
                headers=LINK_NEXT,
            ),
        )
        page = pull_page("acme/widgets", "", {}, transport=first)
        self.assertEqual([item.external_id for item in page.items], ["acme/widgets#7"])
        # The two pull requests are traversed records: the run moved past them.
        self.assertEqual(page.cursor["watermark"], "2026-01-05T10:20:00Z")

        second = transport(
            json_response(REPO), json_response([issue(10, updated_at="2026-01-05T10:30:00Z")])
        )
        page2 = pull_page("acme/widgets", "", page.cursor, transport=second)
        self.assertEqual([item.external_id for item in page2.items], ["acme/widgets#10"])
        self.assertEqual(page2.cursor["watermark"], "2026-01-05T10:30:00Z")
        # The continuation still carries no bound of its own.
        self.assertNotIn("since", second.requests[1]["params"])

    def test_a_walk_beyond_its_own_cap_restarts_from_the_watermark(self):
        cursor = {
            "run_since": "2026-01-05T09:00:00Z",
            "run_bounded": True,
            "page": 3,
            "watermark": "2026-01-05T09:30:00Z",
            "walk_results": WALK_RESULT_CAP - 1,
        }
        fake = transport(
            json_response(REPO),
            json_response(
                [
                    issue(20, updated_at="2026-01-05T09:40:00Z"),
                    issue(21, updated_at="2026-01-05T09:45:00Z"),
                ],
                headers=LINK_NEXT,
            ),
        )
        page = pull_page("acme/widgets", "", cursor, transport=fake)
        self.assertTrue(page.has_more)
        self.assertEqual(page.cursor["page"], 1)
        self.assertEqual(page.cursor["walk_results"], 0)
        self.assertEqual(page.cursor["run_since"], "2026-01-05T09:45:00Z")
        self.assertEqual(page.cursor["watermark"], "2026-01-05T09:45:00Z")


class RefusalTest(unittest.TestCase):
    def test_a_mismatched_query_is_invalid_request(self):
        fake = transport(json_response({"message": "Validation Failed"}, status=422))
        with self.assertRaises(ProviderError) as caught:
            pull_page("acme/widgets", "", {}, transport=fake)
        self.assertEqual(caught.exception.code, "invalid_request")

    def test_a_missing_repository_is_locator_not_found(self):
        fake = transport(json_response({"message": "Not Found"}, status=404))
        with self.assertRaises(ProviderError) as caught:
            pull_page("acme/widgets", "", {}, transport=fake)
        self.assertEqual(caught.exception.code, "locator_not_found")

    def test_an_exhausted_rate_limit_reports_how_long_to_wait(self):
        fake = transport(
            json_response(
                {"message": "API rate limit exceeded"},
                status=403,
                headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1767610000"},
            )
        )
        with self.assertRaises(ProviderError) as caught:
            pull_page("acme/widgets", "", {}, transport=fake)
        self.assertEqual(caught.exception.code, "rate_limited")
        self.assertIsNotNone(caught.exception.retry_after)
        self.assertNotIn("API rate limit exceeded", str(caught.exception))

    def test_a_rejected_credential_is_token_invalid(self):
        fake = transport(json_response({"message": "Bad credentials"}, status=401))
        with self.assertRaises(ProviderError) as caught:
            pull_page("acme/widgets", "ghp_secret", {}, transport=fake)
        self.assertEqual(caught.exception.code, "token_invalid")
        self.assertNotIn("ghp_secret", str(caught.exception))

    def test_a_listing_that_is_not_a_list_is_response_invalid(self):
        fake = transport(json_response(REPO), json_response({"message": "odd"}))
        with self.assertRaises(ProviderError) as caught:
            pull_page("acme/widgets", "", {}, transport=fake)
        self.assertEqual(caught.exception.code, "response_invalid")

    def test_an_issue_without_a_time_is_a_provider_shape_fault(self):
        broken = issue(7)
        del broken["updated_at"]
        fake = transport(json_response(REPO), json_response([broken]))
        with self.assertRaises(ProviderError) as caught:
            pull_page("acme/widgets", "", {}, transport=fake)
        self.assertEqual(caught.exception.code, "response_invalid")


if __name__ == "__main__":
    unittest.main()
