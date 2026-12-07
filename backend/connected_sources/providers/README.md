# Connected source providers

One package, one contract, three providers. A connection names a provider and a
locator; this package turns that pair into material with a stable identity, the
provider's own change time, and a checkpoint that survives between syncs.

`connected_sources.providers` is a plain library: no Django, no models, no
database. The HTTP layer that stores a connection, and the worker that schedules
a read, call it exactly as written below. Nothing here reads a credential file,
and nothing here decides what may be connected: consent is the HTTP layer's job.

## The contract

```python
validate_locator(provider: str, locator: str) -> str
    # the normalised locator, or ProviderError. Pure: no request is made.

SourceItem(external_id: str, title: str, text: str, url: str, changed_at: datetime)
    # changed_at must be timezone-aware; every field is the provider's own value.

PullPage(items: tuple[SourceItem, ...], cursor: dict, has_more: bool)

pull_page(provider: str, locator: str, token: str, cursor: dict) -> PullPage
    # keyword-only extras: transport= (tests), limit= (page size, provider-capped)

ProviderError(code: str)   # .code, .sentence, .status, .retry_after, .as_dict()
```

Rules the types enforce, and what a caller may therefore assume:

* **The cursor is a checkpoint, not a promise.** It stays valid after a
  successful final page, so the next sync knows where the last one stopped.
  `{}` or `None` means "no checkpoint yet" and is the only value that starts a
  read from the beginning. A cursor the adapter cannot read is `cursor_invalid`;
  a cursor the provider no longer accepts is `cursor_expired`. Neither is
  silently converted into "start again", because that would hide a gap.
* **An empty page is not a failure.** `PullPage(items=())` means the provider
  said there is nothing new. Every failure raises `ProviderError`.
* **`external_id` is the provider's identity, stable across syncs.** A record
  delivered twice (see the tie rules below) arrives with the same `external_id`
  and the same `changed_at`, so the consumer deduplicates instead of proposing it
  twice. `last_count` in the HTTP contract should therefore count *newly
  proposed* material, not rows returned.
* **`url` is provenance on the provider**, not a local address, and
  `changed_at` is when the provider says the item changed, not when it was read.
* **Refusals are safe to log.** `ProviderError.detail` never contains a
  credential, an `Authorization` header or a provider response body; any line
  that looks like a secret is stripped before the text is stored.

## Providers

| Provider | Locator | Credential | Reads |
| --- | --- | --- | --- |
| `slack` | public channel ID, `C…` (an `/archives/C…/p…` link is reduced to it) | required, bot or user token with the channel history read scope | `conversations.info`, then `conversations.history`; `auth.test` for the workspace URL used to build a permalink |
| `hubspot` | deal pipeline internal ID (`default`, `6264519`), or `portalId/pipelineId` (`12345/6264519`) when the credential cannot read the account details | required, private-app token | `GET /crm/v3/pipelines/deals`, then `POST /crm/v3/objects/0-3/search`; `GET /account-info/2026-09/details` for the citation portal |
| `github` | `owner/repo` (a `github.com` URL is reduced to it) | **optional**; without one the public rate limit applies | `GET /repos/{owner}/{repo}`, then `GET /repos/{owner}/{repo}/issues` |

Origins are constants (`https://slack.com`, `https://api.hubapi.com`,
`https://api.github.com`). A locator is validated to a provider-shaped
identifier before it becomes a path segment, the assembled URL is checked for
scheme, host, traversal and doubled slashes, and redirects are not followed.

### Page size, ordering, and the provider's own limits

| Provider | Page size | Provider limit | Ordering | Rate limit |
| --- | --- | --- | --- | --- |
| `slack` | `200` default, `999` max | `limit` max 999 (Slack recommends ≤ 200) | newest message first | Tier 3, 50+ per minute; `Retry-After` on 429 |
| `hubspot` | `100` default, `200` max | search `limit` max 200 | `hs_lastmodifieddate` ascending | 5 search requests per second per account |
| `github` | `100` default, `100` max | `per_page` max 100 | `updated_at` ascending | 60 requests/hour unauthenticated, 5,000 authenticated |

## How each adapter keeps its place, and what it re-reads

The rule every adapter follows, and the reason the cursor shapes look the way
they do: **a walk's lower bound is decided once, when the walk starts, and every
page of that walk keeps it — including the absence of a bound.** A provider's
page token belongs to the query that produced it. Re-sending that token with a
newly narrowed bound addresses a *different* result set, so ordinary records
between the two bounds disappear with no error anywhere. That is exactly the
defect this package now prevents, and it is why the committed watermark moves
only when a walk completes or restarts.

**Slack** stores `{"latest": "<newest ts delivered>", "walk": "<lowest ts
delivered in this walk, or empty>", "next": "<Slack cursor or empty>"}`. A fresh
walk asks for `oldest = latest` (exclusive), so a message arrives once. A walk
that spans pages carries `next`, and its floor is the *lowest* timestamp it has
delivered — the point below which nothing has been read — so a continued walk
never narrows. A finished walk clears the floor, which is what makes the next run
start at the watermark again. `has_more` is passed through as `True` only with a
cursor that can reach the rest; a `has_more` with no cursor is
`response_invalid`, never "end of history".

**HubSpot** stores `{"watermark_ms": <committed bound or null>, "floor_ms":
<this walk's fixed bound or null>, "floor_set": <bool>, "after": "<search cursor
or empty>", "walk_results": <int>, "portal_id": "<verified or declared>"}`. The
search filters on `pipeline EQ <id>` plus `hs_lastmodifieddate GTE <floor>` with
one ascending sort on that same property, which is the documented maximum (one
sort rule per search). `floor` is set once: from `watermark_ms` for a bounded
walk, or to nothing at all for a first, unbounded read — and every later page
keeps that same choice. The committed `watermark_ms` advances only when the walk
finishes, and then to the newest modification time read minus a 60 s rewind, so a
record written into the already-read band during the walk is picked up next run.
The inclusive bound plus that rewind is the tie rule: the boundary millisecond is
re-delivered rather than skipped.

**HubSpot's 10,000-result query cap** is handled rather than hit. When a walk
reaches 10,000 traversed rows the adapter does not send the next request (which
the provider documents will fail with a 400): it returns the rows it read and a
cursor that restarts the same walk from the newest modification time. Everything
at or below that time has been read in ascending order, so nothing is skipped;
the boundary millisecond is re-read on purpose. A 400 whose message names the
10,000 limit is mapped to `cursor_expired` if it ever arrives anyway.

**GitHub** stores `{"run_since": "<this walk's fixed bound or empty>",
"run_bounded": <bool>, "page": <int>, "watermark": "<newest updated_at
traversed>", "walk_results": <int>}`. `since` is chosen once, when a walk starts
(`watermark - 60 s`, or nothing for an unbounded first read) and every page of
that walk sends the same value or none at all. The watermark advances on every
page for *every traversed record*, pull requests included, because the sort is
`updated` ascending: records later in the walk all have an update time at or
after the high-water mark. This package's own bound (10,000 traversed records per
walk — not a GitHub limit) restarts a walk from the high-water mark instead of
paging on forever.

The shared rule: **re-delivery at a boundary is deliberate; a silent skip is a
defect.** Ties are always resolved in favour of reading something twice.

## Refusals

| Code | Meaning | What the caller should do |
| --- | --- | --- |
| `locator_invalid` | malformed identifier | show `sentence` next to the field |
| `locator_not_public` | DM, private channel, private repository | refuse the connection, do not retry |
| `locator_unsupported` | a kind of thing not readable here | refuse the connection |
| `locator_not_found` | well formed, provider has no such thing | ask for a different identifier |
| `token_missing` / `token_invalid` / `token_expired` | credential absent, rejected, or no longer valid | prompt for a new credential |
| `insufficient_scope` | credential granted but cannot read this | prompt for a credential with the scope |
| `not_member` | credential is real but not in the channel | refuse; the app must be invited |
| `rate_limited` | provider asked us to wait | record `retry_after`, `last_status = partial` |
| `cursor_expired` | checkpoint too old for the provider | drop the cursor (`{}`) and read again |
| `cursor_invalid` | checkpoint is not one this package wrote | drop the cursor and read again |
| `invalid_request` | provider refused the request's shape | a defect here, not a user error |
| `response_invalid` | provider answered with something that is not its API | `last_status = failed` |
| `provider_unavailable` / `transport_error` | provider down or unreachable | retry later, `last_status = failed` |
| `provider_unknown` | no adapter for that name | a defect at the call site |

`last_status` in the HTTP contract is the caller's to decide: `succeeded` when a
read returned a page, `partial` when it returned material *and* a retryable
refusal, `failed` when nothing was read. A refusal is never reported as
`succeeded` with zero items.

## Documented limitations

These are real, measured against the provider's documented API, and belong in
whatever the product says about a connection:

1. **Slack edits to older messages are invisible.** `conversations.history`
   reads messages by `ts` between `oldest` and now; there is no modified-since
   feed. An edit to a message older than the last sync's watermark is not
   delivered. New messages, and edits to messages inside the current walk, are.
2. **Slack permalinks need the workspace.** The URL is built from the `url`
   `auth.test` returns; when that call returns no workspace URL the item links to
   `https://slack.com/app_redirect?channel=…`, which resolves for a signed-in
   member.
3. **HubSpot touches, not deletions.** A deal that is archived or deleted after
   the watermark is not reported as removed; archived deals are still returned by
   search while they exist in the recycling bin. Deletion is out of scope for
   this adapter.
4. **HubSpot search windows.** "The search endpoints are limited to 10,000 total
   results for any given query. Attempting to page beyond 10,000 will result in a
   400 error." A first read of a pipeline with more than 10,000 deals therefore
   completes over several walks: each walk ends with a restart continuation, and
   the sync reports `partial` while more remains. Nothing is skipped, but a very
   large pipeline takes several syncs to read once.
5. **HubSpot citations need a portal, and this adapter never invents one.** A
   deal has no public page; the citation is
   `https://app.hubspot.com/contacts/<portal>/record/0-3/<id>`. The portal comes
   from `GET /account-info/2026-09/details` (which declares the `oauth` scope, so
   a private-app token usually cannot read it) or from the operator's
   `portalId/pipelineId` locator. With neither, the item links to its own
   documented API record `https://api.hubapi.com/crm/v3/objects/0-3/<id>` rather
   than to a made-up portal number. A declared portal that disagrees with the
   account the credential belongs to is refused as `locator_not_found`.
6. **GitHub pull requests are excluded by design.** The issues endpoint returns
   them; anything with a `pull_request` key is dropped as an item, while still
   advancing the run's watermark.
7. **GitHub deletions and transfers are not reported.** A deleted issue simply
   stops appearing (there is no tombstone), a transferred issue arrives under its
   new repository name, and a closed issue is read through the same `state=all`
   listing.
8. **GitHub comment activity is not read.** `updated_at` moves when a comment is
   added, so the issue is re-proposed, but the comment bodies are not fetched.
9. **Slack deletions after a read are not retracted.** Once a message has been
   proposed, deleting it in Slack does not delete the proposal; a
   `message_deleted` / `tombstone` event is skipped as an item. A message deleted
   before it is read is simply absent.
10. **Slack's channel ACL is affirmative.** `conversations.info` must report
    `is_private`, `is_group`, `is_ext_shared`, `is_org_shared`,
    `is_pending_ext_shared` and `is_shared` as present and `false`; a missing or
    non-boolean field is a refusal (`locator_not_public`), never an assumption. A
    channel shared with other workspaces is refused even inside one Enterprise
    Grid org, because one workspace cannot consent for the others. A channel the
    app is not a member of is `not_member`.
11. **Public material only.** Private channels, DMs and private repositories are
   refused after the provider itself reports them, not merely by the shape of the
   locator. A private repository is refused even when a credential that could
   open it was supplied.

## Tests

`tests/` drives every adapter through a fake transport: no socket is opened and
no credential is used. `tests/test_http.py` additionally drives the production
`HttpxTransport` through `httpx.MockTransport`.

```sh
cd backend
python3 -m pytest connected_sources/providers/tests -p no:django -o addopts="--import-mode=importlib" -q
```

`use_transport(...)` in `http.py` is the injection seam for code that calls
`pull_page` without passing a transport.

## Reference documentation

* Slack: `conversations.history`, `conversations.info`, `auth.test`, and the
  pagination and rate-limit notes on `docs.slack.dev/reference/methods/`.
* HubSpot: "Search for deals" (`filterGroups`, `sorts`, `limit` 200, `after`,
  5 requests/second, "limited to 10,000 total results for any given query"),
  "Retrieve pipelines", "Retrieve account details"
  (`GET /account-info/2026-09/details`, `portalId`, `oauth` scope), and the deal
  object's default properties on `developers.hubspot.com`.
* GitHub: "List repository issues" (`since`, `sort`, `direction`, `per_page`
  100, `page`, issues include pull requests) and "Using pagination in the REST
  API" (the `Link` header) on `docs.github.com`, REST API version `2022-11-28`.
