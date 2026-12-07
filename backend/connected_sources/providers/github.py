"""Read the issues of one public GitHub repository, forward in update time.

What this adapter reads, and what it refuses:

* **Public repositories only, and no credential needed.** The repository's own
  record is read first: ``private: true`` is refused as ``locator_not_public``
  even when a credential that could open it was supplied, because the consent
  this product records is consent to share *public* material. A token is
  optional and only ever raises the rate limit; it is never needed to read.
* **Issues, not pull requests.** GitHub's issue endpoints return pull requests
  too; anything carrying the ``pull_request`` key is dropped as an item. It is
  NOT dropped as a traversed record: its ``updated_at`` still advances the
  run's high-water mark, so a page that happens to contain only pull requests
  still moves the next run forward instead of re-reading the same page forever.
* **The run's lower bound is fixed, including its absence.** ``since`` is chosen
  once, when a walk starts, and every page of that walk sends the same value (or
  no ``since`` at all when the walk started unbounded). This is the correction to
  a real defect: page 1 was fetched with no ``since``, page 2 was refetched as a
  NEW ``since=<watermark>&page=2`` query, and the offset then meant a different
  result set — ordinary issues between page 1's newest update and the new bound
  were skipped with no error anywhere.
* **The watermark advances for everything traversed**, on every page, because the
  sort is ``updated`` ascending: records later in the walk all have an update
  time at or after the high-water mark, so an interrupted walk resumes from a
  truthful watermark and a lost walk re-reads rather than skips.
* **Ties and the bounded walk.** ``updated_at`` is second-granular and ``since``
  filters on it, so a fresh walk starts ``REWIND_SECONDS`` before the watermark:
  a record that lands in the boundary second is re-delivered with the same
  ``owner/repo#number`` identity rather than dropped. A walk stops after
  :data:`WALK_RESULT_CAP` traversed records and returns a continuation that
  restarts from the high-water mark, so an unbounded first read of a huge
  repository converges across syncs instead of paging forever.

Documented facts this module relies on (``docs.github.com``, REST API
``2022-11-28``):

* ``GET /repos/{owner}/{repo}/issues`` — ``state``, ``sort`` (``created``,
  ``updated``, ``comments``), ``direction``, ``since`` (ISO 8601, "only results
  last updated after the given time"), ``per_page`` (maximum 100), ``page``.
  The endpoint returns issues *and* pull requests; pull requests are identified
  by the ``pull_request`` key.
* Pagination is by ``page`` with a ``Link`` header carrying ``rel="next"``; the
  REST API publishes no page ceiling for this endpoint, so the ceiling this
  module enforces is its own bound, named as such.
* ``GET /repos/{owner}/{repo}`` — returns ``private``, ``full_name``,
  ``html_url``.

Known limits, stated rather than papered over: a deleted issue is not reported
as deleted (there is no tombstone), an edited comment moves the issue's
``updated_at`` but the comment text is not read, and a transferred issue arrives
under its new repository name with the same number.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from .contracts import ProviderError, PullPage, SourceItem, coerce_cursor
from .http import DEFAULT_TIMEOUT_SECONDS, Transport, current_transport, fixed_url

#: The only origin this adapter will ever talk to.
GITHUB_ORIGIN = "https://api.github.com"

#: Documented page ceiling, and the API version this adapter was written to.
PER_PAGE_MAX = 100
DEFAULT_LIMIT = 100
API_VERSION = "2022-11-28"

#: How far before the watermark the next run starts, to cover second-granular ties.
REWIND_SECONDS = 60

#: This module's own bound on one walk, not a documented GitHub limit.
WALK_RESULT_CAP = 10_000

#: Longest text carried into one item. Truncation is labelled in the text.
MAX_TEXT_CHARS = 50_000

_SEGMENT = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_HOST_PREFIX = re.compile(r"^[a-z]+://[^/]+/", re.I)
_USER_AGENT = "BinahConnectedSources/1.0 (+connected sources)"


def validate_locator(locator: str) -> str:
    """``owner/repo`` in canonical lower case, or a refusal saying what to paste."""

    raw = str(locator or "").strip()
    if not raw:
        raise ProviderError("locator_invalid", "Paste a repository as owner/repo.")
    if "://" in raw:
        raw = _HOST_PREFIX.sub("", raw)
    raw = raw.split("#", 1)[0].split("?", 1)[0].strip().strip("/")
    if raw.endswith(".git"):
        raw = raw[: -len(".git")]
    parts = [part for part in raw.split("/") if part]
    if len(parts) != 2:
        raise ProviderError(
            "locator_invalid", "A repository is exactly owner/repo, with no extra path."
        )
    owner, repo = parts
    for part in (owner, repo):
        if part in {".", ".."} or not _SEGMENT.match(part):
            raise ProviderError(
                "locator_invalid", "A repository name is letters, digits, dot, hyphen or underscore."
            )
    return f"{owner.lower()}/{repo.lower()}"


def _headers(token: str) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": _USER_AGENT,
    }
    credential = str(token or "").strip()
    if credential:
        headers["Authorization"] = f"Bearer {credential}"
    return headers


def _error_for(response) -> ProviderError:
    """Map a GitHub refusal to a code, without copying its body anywhere."""

    status = response.status
    retry_after = response.retry_after()
    remaining = response.header("x-ratelimit-remaining").strip()
    if status == 429 or (status == 403 and (remaining == "0" or retry_after is not None)):
        return ProviderError(
            "rate_limited",
            "GitHub rate limited this read.",
            status=status,
            retry_after=retry_after,
        )
    if status == 401:
        return ProviderError("token_invalid", "GitHub rejected the credential.", status=status)
    if status in {404, 410}:
        return ProviderError(
            "locator_not_found", "GitHub has no such repository.", status=status
        )
    if status == 422:
        return ProviderError(
            "invalid_request", "GitHub refused the query's shape.", status=status
        )
    if status == 403:
        return ProviderError(
            "insufficient_scope", "GitHub refused this read.", status=status
        )
    if status >= 500:
        return ProviderError(
            "provider_unavailable",
            "GitHub is not answering normally.",
            status=status,
            retry_after=retry_after,
        )
    return ProviderError(
        "invalid_request", f"GitHub refused the request ({status}).", status=status
    )


def _send(
    transport: Transport,
    path: str,
    *,
    token: str,
    params: Mapping[str, str] | None = None,
) -> tuple[Mapping[str, Any] | list[Any], Any]:
    response = transport.request(
        "GET",
        fixed_url(GITHUB_ORIGIN, path),
        headers=_headers(token),
        params=params,
        timeout=DEFAULT_TIMEOUT_SECONDS,
    )
    if response.status >= 400:
        raise _error_for(response)
    payload = response.json()
    if not isinstance(payload, (Mapping, list)):
        raise ProviderError(
            "response_invalid", "GitHub answered with an unexpected shape.", status=response.status
        )
    return payload, response


def _next_page(response) -> bool:
    link = response.header("link")
    if not link:
        return False
    for part in link.split(","):
        if 'rel="next"' in part:
            return True
    return False


def _assert_public(transport: Transport, slug: str, token: str) -> Mapping[str, Any]:
    """The repository's own record; refuses a private repository outright."""

    payload, _response = _send(transport, f"/repos/{slug}", token=token)
    if not isinstance(payload, Mapping):
        raise ProviderError("response_invalid", "GitHub answered without repository details.")
    if payload.get("private") is True:
        raise ProviderError(
            "locator_not_public", "Private repositories cannot be connected.", status=200
        )
    return dict(payload)


def _timestamp(value: Any) -> datetime | None:
    text = str(value or "").strip().replace("Z", "+00:00")
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _iso(moment: datetime) -> str:
    """GitHub's documented ``since`` format: ``YYYY-MM-DDTHH:MM:SSZ``."""

    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _labels(issue: Mapping[str, Any]) -> list[str]:
    names = []
    for label in issue.get("labels") or []:
        if isinstance(label, Mapping):
            name = str(label.get("name") or "").strip()
            if name:
                names.append(name)
        elif isinstance(label, str) and label.strip():
            names.append(label.strip())
    return names


def _text_for(issue: Mapping[str, Any]) -> str:
    """The issue body, preceded by the state and labels a reader needs to place it."""

    lines = [f"state: {str(issue.get('state') or 'unknown')}"]
    labels = _labels(issue)
    if labels:
        lines.append(f"labels: {', '.join(labels)}")
    body = str(issue.get("body") or "").strip()
    text = "\n".join(lines)
    if body:
        text = f"{text}\n\n{body}"
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS] + f"\n\n[text truncated at {MAX_TEXT_CHARS} characters]"
    return text


def _page_number(value: Any) -> int:
    if value in (None, 0, ""):
        return 1
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProviderError("cursor_invalid", "The reading checkpoint's page is not a number.")
    if value < 1:
        raise ProviderError("cursor_invalid", "The reading checkpoint's page is not a page.")
    return int(value)


def pull_page(
    locator: str,
    token: str,
    cursor: Mapping[str, Any] | None = None,
    *,
    transport: Transport | None = None,
    limit: int = DEFAULT_LIMIT,
) -> PullPage:
    """One page of repository issues, plus the checkpoint for the next call.

    Cursor fields:

    ``run_since``     the walk's fixed lower bound (``""`` = the walk is unbounded)
    ``run_bounded``   whether ``run_since`` is a bound at all, so "absent" survives
    ``page``          the next page inside THIS walk
    ``watermark``     newest update time traversed so far (advances every page)
    ``walk_results``  records traversed in this walk, the module's own cap
    """

    slug = validate_locator(locator)
    if limit < 1 or limit > PER_PAGE_MAX:
        raise ValueError(f"github limit must be 1..{PER_PAGE_MAX}")

    state = coerce_cursor(cursor)
    page = _page_number(state.get("page"))
    watermark_text = str(state.get("watermark") or "").strip()
    watermark = _timestamp(watermark_text) if watermark_text else None
    if watermark_text and watermark is None:
        raise ProviderError("cursor_invalid", "The reading checkpoint's watermark is not a time.")

    bounded = state.get("run_bounded")
    if bounded is not None and not isinstance(bounded, bool):
        raise ProviderError("cursor_invalid", "The reading checkpoint's bound flag is not a boolean.")
    bound_text = str(state.get("run_since") or "").strip()
    bound = _timestamp(bound_text) if bound_text else None
    if bound_text and bound is None:
        raise ProviderError("cursor_invalid", "The reading checkpoint's lower bound is not a time.")
    walk_results = state.get("walk_results")
    if walk_results in (None, ""):
        walk_results = 0
    elif isinstance(walk_results, bool) or not isinstance(walk_results, int) or walk_results < 0:
        raise ProviderError("cursor_invalid", "The reading checkpoint's traversal count is not a number.")

    starting_walk = page <= 1 and not bound_text
    if starting_walk:
        # ONE decision about the bound, made when the walk starts. An absent
        # watermark means an unbounded walk, and every later page of it stays
        # unbounded — deriving a `since` here from this page's newest record is
        # what turned page 2 into a different query and skipped records.
        bounded = watermark is not None
        bound = watermark - timedelta(seconds=REWIND_SECONDS) if watermark is not None else None
    elif bounded is None:
        raise ProviderError(
            "cursor_invalid", "The reading checkpoint does not say whether its walk was bounded."
        )

    credential = str(token or "").strip()
    client = transport or current_transport()
    repository = _assert_public(client, slug, credential)
    full_name = str(repository.get("full_name") or slug)
    default_url = str(repository.get("html_url") or f"https://github.com/{full_name}")

    params = {
        "state": "all",
        "sort": "updated",
        "direction": "asc",
        "per_page": str(limit),
        "page": str(page),
    }
    if bounded and bound is not None:
        params["since"] = _iso(bound)

    payload, response = _send(client, f"/repos/{full_name}/issues", token=credential, params=params)
    if not isinstance(payload, list):
        raise ProviderError("response_invalid", "GitHub answered without an issue list.")

    walk_results += len(payload)
    newest = watermark
    items: list[SourceItem] = []
    for issue in payload:
        if not isinstance(issue, Mapping):
            continue
        # Traversed records advance the watermark even when they are not items:
        # a page of pull requests must still move the next run forward.
        changed = _timestamp(issue.get("updated_at")) or _timestamp(issue.get("created_at"))
        if changed is not None:
            newest = changed if newest is None else max(newest, changed)
        if "pull_request" in issue:
            continue
        number = issue.get("number")
        if not isinstance(number, int):
            continue
        if changed is None:
            raise ProviderError(
                "response_invalid", "A GitHub issue arrived without an update time."
            )
        title = str(issue.get("title") or "").strip() or f"Issue {number}"
        items.append(
            SourceItem(
                external_id=f"{full_name}#{number}",
                title=f"#{number} {title}"[:200],
                text=_text_for(issue),
                url=str(issue.get("html_url") or f"{default_url}/issues/{number}"),
                changed_at=changed,
            )
        )

    more_pages = _next_page(response)
    watermark_text_out = _iso(newest) if newest is not None else ""
    if more_pages and walk_results >= WALK_RESULT_CAP:
        # This module's own bound: restart the walk from the high-water mark
        # instead of paging on. The next page would otherwise be an unbounded
        # depth of provider calls in one walk.
        return PullPage(
            items=tuple(items),
            cursor={
                "run_since": watermark_text_out,
                "run_bounded": True,
                "page": 1,
                "watermark": watermark_text_out,
                "walk_results": 0,
            },
            has_more=True,
        )
    return PullPage(
        items=tuple(items),
        cursor={
            "run_since": _iso(bound) if (more_pages and bounded and bound is not None) else "",
            "run_bounded": bool(more_pages and bounded),
            "page": page + 1 if more_pages else 1,
            "watermark": watermark_text_out,
            "walk_results": walk_results if more_pages else 0,
        },
        has_more=more_pages,
    )


__all__ = [
    "API_VERSION",
    "DEFAULT_LIMIT",
    "GITHUB_ORIGIN",
    "MAX_TEXT_CHARS",
    "PER_PAGE_MAX",
    "REWIND_SECONDS",
    "WALK_RESULT_CAP",
    "pull_page",
    "validate_locator",
]
