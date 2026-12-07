# connected sources

Pull material from a public source a workspace chose, and hand it to **review** —
never to accepted knowledge. Everything this app produces is a proposal.

## What it owns, and what it does not

| Owns | Does not own |
| --- | --- |
| the connection: provider, locator, sealed credential, consent flags, checkpoint cursor, last run's status | the provider adapters — they live behind `connected_sources.providers` (`validate_locator`, `pull_page`, `ProviderError`) |
| the pull loop: bounded pages, per-change idempotency, a recheck before every call, cursors written only after the proposals they cover are durable | review — every item becomes a `proposed` Brain page/claim through `organization_knowledge.brain_external_ingest.ingest_external_signal`, the existing governed door |
| the `/api/v1/sources/` surface for a workspace administrator | the nightly switch — that is the domain's route (`organization_knowledge.brain_views.BrainDreamingSettingsView`) |

## Two separate consents

1. **`share_with_workspace`** is required at creation. It is the consent that makes
   proposing this source's material into the workspace's review queue legitimate.
2. **`model_assisted`** is optional and **off by default**. When it is on, the text of
   items from that source is sent to the workspace's configured **decision** (Jev, the
   same call Add Knowledge makes) and **extraction** (the Aria/compatible completion)
   providers, which can incur charges. The exact sentence the create form must show is
   served by the API as `model_assist_consent`, so the client cannot describe the
   setting differently from the code that enforces it.

An unopted source is classified by a fixed table plus a closed keyword rule
(`classification.py`) and makes no outbound model call. An opted source is classified
by `model_assist.classify`, which:

* asks `brain_suggest.classify_scope` first and **sends nothing** when the text reads as
  one person's private preference;
* reuses `brain_suggest.suggest(text=, title_hint=, organization_id=, completion=)`;
* accepts a model sentence as the claim **only** if it is literally present in the
  item's own text, and otherwise keeps the deterministic sentence;
* spends a bounded budget per run (`MAX_MODEL_ITEMS_PER_SCHEDULED_RUN`), and reports
  `not_requested` / `used` / `unavailable` / `refused_private` / `budget` on the
  connection so "rules only" and "the model was unavailable" are different facts;
* is never consulted twice for the same content: an unchanged item matches its
  receipt's content hash and is skipped before any provider is called.

A synchronous, operator-triggered sync runs with a **zero** model budget
(`MAX_MODEL_ITEMS_PER_INTERACTIVE_RUN`): one model latency per item does not fit in an
HTTP request. The connection then reports `budget`, truthfully.

## The pull loop, in order

1. Read the connection in a short transaction; hold nothing while a provider is called.
2. Before **each** provider call, re-check `enabled`, the consent flags, the credential
   fingerprint and the exact cursor. A source disabled mid-run stops immediately.
3. Re-check again **before storing the page**: material is not proposed after the
   workspace withdrew the source.
4. Propose each changed item through the review door, recording a receipt
   (`(connection, external_id)`) with the content hash, the provider's own time and the
   page/claim it became.
5. Advance the cursor only after step 4 is durable, in one fenced transaction that also
   writes the status and count — so a reader never sees a cursor from one run and a
   status from another.

A page that carried an item nobody could store (`invalid_item`) or an item whose
proposal raised (`proposal_error`) does **not** move the cursor: the next run re-reads
that page and retries, and the connection reports `partial` with the code. An older
version of an item arriving after a newer one is counted and ignored; it cannot revert
content or a supersession pointer.

## Identity belongs to the connection

Every claim reference is

```
connected-source:<connection id>:<provider>:<external id>:<content hash prefix>
```

The connection comes first because two connections of one provider legitimately reuse a
provider id — two HubSpot portals both have deal `987`, two Slack workspaces both have
`C0123:1767609900.000200`. Keyed on provider + external id alone, a new page from one
connection could supersede the accepted page of the other. An over-long item id is
replaced by a stable hash of the whole identity, so it can neither be truncated onto
another item's reference nor collide with one.

## Scheduled pulls

* Task `connected_sources.run_scheduled_pull_for_organization`, family
  `connected_sources.scheduled_pull`, hourly from UTC hour 0, one organization per
  delivery, registered as a `SegmentedTaskOutboxTask` (it calls adapters, so it must not
  hold a transaction open).
* Per run: `MAX_PAGES_PER_SCHEDULED_RUN` provider pages per connection, and
  `MAX_CONNECTIONS_PER_SCHEDULED_RUN` connections per organization.
* **Rotation, not starvation.** Candidates are ordered by `last_synced_at` (never
  synced first) and then `created_at`, so no connection sits permanently behind the
  first *n*. A plain `ORDER BY created_at LIMIT 50` did exactly that.

## Provider limits this app depends on

Documented in `providers/README.md`, and worth repeating where the scheduler reads it: a
HubSpot search cannot page past 10,000 results (the adapter restarts the walk instead of
failing), GitHub pages by `Link: rel="next"` with no published ceiling (this app bounds a
walk itself), Slack edits older than the watermark are invisible with no modified-since
feed, and a HubSpot citation needs a portal that is verified or declared — never invented.

## Tests

```sh
cd backend
# adapters: no Django, no database, no socket
python3 -m pytest connected_sources/providers/tests -p no:django -o addopts="--import-mode=importlib" -q
# this app: real PostgreSQL, real review door, fake provider module
python3 -m pytest connected_sources -o addopts="--import-mode=importlib" -q
```

`tests/conftest.py` installs a fake `connected_sources.providers` in `sys.modules`, which
is also the proof that the integration seam has exactly one entry point.
`binah/tests/test_connected_cycle.py` goes further: real adapter modules over fake HTTP
transports, a real pull, a real review decision, and a real dreaming night.
