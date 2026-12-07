"""Read one HubSpot deal pipeline, forward in modification time.

What this adapter reads, and how it keeps its place:

* **One pipeline.** The locator is a deal pipeline's internal ID, optionally
  prefixed by the portal it lives in (``12345/6264519``). The pipeline list is
  fetched first, so an ID that does not exist in this portal is refused as
  ``locator_not_found`` before any deal is read — a typo must not look like an
  empty pipeline.
* **Forward, by modification time.** Deals are searched with
  ``hs_lastmodifieddate`` ``GTE`` the run's lower bound and a single ascending
  sort on the same property.
* **The lower bound is the RUN's, and it is fixed for the whole walk.** A walk
  that spans pages keeps the bound it started with, including its absence: a
  first read (no watermark) continues with NO lower bound, instead of being
  turned into a bounded query halfway through. This is the correction to a real
  defect: HubSpot's ``after`` token belongs to the query that produced it, so
  re-sending ``after`` together with a *new* ``GTE`` watermark is a different
  query whose offset means something else, and ordinary records between the two
  bounds were skipped without any error. The committed watermark advances only
  when the walk completes (or when the walk has to restart at the result cap),
  never between pages.
* **Ties.** The filter is inclusive, so a record at the boundary millisecond is
  re-delivered rather than dropped, and the next run starts ``REWIND_MS`` before
  the last delivered modification time. HubSpot search is not a snapshot, so a
  record written into the already-read band during a walk is picked up by that
  rewind. A re-delivered item keeps its own ``external_id``, so the receipt's
  content hash recognises it and nothing is proposed twice.
* **The 10,000-result cap is handled, not hit.** A search query cannot page past
  10,000 results. When a walk reaches that many rows the adapter never sends the
  request that would fail: it returns the rows it read and a cursor that
  restarts the same walk from the newest delivered modification time. Everything
  at or below that time has been read, so nothing is skipped; the boundary
  millisecond is re-read deliberately.
* **A citation opens the record.** HubSpot's API has no human page for a deal,
  so the item's URL is ``https://app.hubspot.com/contacts/<portal>/record/0-3/<id>``
  — and the portal is never guessed. It comes from one of two places: the
  portal the credential actually belongs to (``GET /account-info/.../details``,
  verified upstream), or a portal the operator wrote into the locator. When
  neither is available the item links to the record's own API URL rather than a
  portal number this code invented.

Documented facts this module relies on (``developers.hubspot.com``):

* ``POST /crm/v3/objects/0-3/search`` — deals search; ``filterGroups`` (max 5
  groups, 6 filters each, 18 total), ``sorts`` with one rule of
  ``{propertyName, direction}``, ``limit`` up to 200, ``after`` from
  ``paging.next.after``; 5 requests per second per account. "The search
  endpoints are limited to 10,000 total results for any given query. Attempting
  to page beyond 10,000 will result in a 400 error."
* ``GET /crm/v3/pipelines/deals`` — ``results[]`` of ``{id, label, stages[]}``.
* ``GET /account-info/2026-09/details`` — ``portalId``, ``uiDomain``; declares
  the ``oauth`` scope, so a private app token without it cannot read this and the
  locator's own portal is used instead.
* Deals' default properties include ``pipeline`` and ``dealstage``; the pipeline
  and stage internal IDs are what the API reads and writes.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from .contracts import ProviderError, PullPage, SourceItem, coerce_cursor
from .http import DEFAULT_TIMEOUT_SECONDS, Transport, current_transport, fixed_url

#: The only API origin this adapter will ever talk to.
HUBSPOT_ORIGIN = "https://api.hubapi.com"

#: The only human origin it builds a citation on.
HUBSPOT_APP_ORIGIN = "https://app.hubspot.com"

#: Deals pipeline resource, deals search path, and the account-details read.
PIPELINES_PATH = "/crm/v3/pipelines/deals"
SEARCH_PATH = "/crm/v3/objects/0-3/search"
ACCOUNT_DETAILS_PATH = "/account-info/2026-09/details"

#: Documented page ceiling for a search request.
SEARCH_LIMIT_MAX = 200
DEFAULT_LIMIT = 100

#: Documented ceiling on the total results of one search query.
WALK_RESULT_CAP = 10_000

#: How far before the last delivered modification time the next run starts, to
#: cover records written into the already-read band during a walk. Re-delivery of
#: a handful of records is the price; a skipped record is a defect.
REWIND_MS = 60_000

#: The properties the item's text is built from, all documented deal properties.
PROPERTIES = (
    "dealname",
    "dealstage",
    "pipeline",
    "amount",
    "closedate",
    "hs_lastmodifieddate",
)

#: Longest text carried into one item. Truncation is labelled in the text.
MAX_TEXT_CHARS = 50_000

_PIPELINE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_PORTAL_ID = re.compile(r"^[0-9]{1,20}$")


def validate_locator(locator: str) -> str:
    """``pipeline`` or ``portal/pipeline``, or a refusal saying what to paste.

    The optional portal prefix is what lets the adapter build a citation that
    opens the deal in the operator's own portal when the credential cannot read
    the account-details endpoint. It is validated as digits and never inferred.
    """

    raw = str(locator or "").strip()
    if not raw:
        raise ProviderError(
            "locator_invalid",
            "Paste the deal pipeline ID, such as 6264519, or portal/pipeline, such "
            "as 12345/6264519.",
        )
    if "://" in raw:
        raise ProviderError(
            "locator_unsupported",
            "Paste portal/pipeline (12345/6264519), not a link.",
        )
    if raw.startswith("/") or raw.endswith("/"):
        raise ProviderError(
            "locator_invalid",
            "Use portal/pipeline, such as 12345/6264519, with no slash at either end.",
        )
    parts = [part.strip() for part in raw.split("/") if part.strip()]
    if len(parts) == 1:
        pipeline = parts[0]
        portal = ""
    elif len(parts) == 2:
        portal, pipeline = parts
        if not _PORTAL_ID.match(portal):
            raise ProviderError(
                "locator_invalid",
                "The portal ID before the slash is digits only, such as 12345.",
            )
    else:
        raise ProviderError(
            "locator_invalid",
            "Use portal/pipeline, such as 12345/6264519, with exactly one slash.",
        )
    if not _PIPELINE_ID.match(pipeline):
        raise ProviderError(
            "locator_invalid", "A pipeline ID is letters, digits, hyphen or underscore."
        )
    return f"{portal}/{pipeline}" if portal else pipeline


def split_locator(locator: str) -> tuple[str, str]:
    """``(portal, pipeline)`` from a validated locator; the portal may be ``""``."""

    normalized = validate_locator(locator)
    if "/" in normalized:
        portal, pipeline = normalized.split("/", 1)
        return portal, pipeline
    return "", normalized


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _error_for(response, payload: Mapping[str, Any] | None) -> ProviderError:
    """Map a HubSpot refusal to a code, reading only its category and status.

    The message body is never copied into our error text: it can echo the
    request, and the request carries a credential. ``category`` is a documented
    enum, which is enough to choose the next action.
    """

    category = ""
    message = ""
    if isinstance(payload, Mapping):
        category = str(payload.get("category") or "")
        message = str(payload.get("message") or "")
    retry_after = response.retry_after()
    status = response.status
    if status == 429 or category == "RATE_LIMIT":
        return ProviderError(
            "rate_limited", "HubSpot rate limited this read.", status=status, retry_after=retry_after
        )
    if category in {"EXPIRED_AUTHENTICATION", "REVOKED_AUTHENTICATION"}:
        return ProviderError("token_expired", "The HubSpot credential is no longer valid.", status=status)
    if status == 401 or category in {"INVALID_AUTHENTICATION", "UNAUTHORIZED"}:
        return ProviderError("token_invalid", "HubSpot rejected the credential.", status=status)
    if category in {"MISSING_SCOPES", "MISSING_SCOPES_AND_SENSITIVE_SCOPES"} or status == 403:
        return ProviderError(
            "insufficient_scope",
            "The credential cannot read deals in this portal.",
            status=status,
        )
    if status == 404 or category == "OBJECT_NOT_FOUND":
        return ProviderError("locator_not_found", "HubSpot has no such deal pipeline.", status=status)
    if status == 400 or category == "VALIDATION_ERROR":
        if "10,000" in message or "10000" in message:
            # The documented result cap, reached from the provider's side.
            return ProviderError(
                "cursor_expired",
                "This HubSpot search reached its 10,000-result limit.",
                status=status,
            )
        return ProviderError(
            "invalid_request",
            "HubSpot refused the search request's shape.",
            status=status,
        )
    if status >= 500:
        return ProviderError(
            "provider_unavailable",
            "HubSpot is not answering normally.",
            status=status,
            retry_after=retry_after,
        )
    return ProviderError(
        "provider_unavailable",
        f"HubSpot refused the request ({category or status}).",
        status=status,
        retry_after=retry_after,
    )


def _send(
    transport: Transport,
    method: str,
    path: str,
    *,
    token: str,
    body: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    response = transport.request(
        method,
        fixed_url(HUBSPOT_ORIGIN, path),
        headers=_headers(token),
        body=body,
        timeout=DEFAULT_TIMEOUT_SECONDS,
    )
    if response.status >= 400:
        payload: Mapping[str, Any] | None = None
        try:
            candidate = response.json()
        except ProviderError:
            candidate = None
        if isinstance(candidate, Mapping):
            payload = candidate
        raise _error_for(response, payload)
    payload = response.json()
    if not isinstance(payload, Mapping):
        raise ProviderError(
            "response_invalid", "HubSpot answered with an unexpected shape.", status=response.status
        )
    return dict(payload)


def _known_pipeline(transport: Transport, token: str, pipeline_id: str) -> Mapping[str, Any]:
    """The pipeline's own record, or a refusal that says it is not in this portal."""

    payload = _send(transport, "GET", PIPELINES_PATH, token=token)
    results = payload.get("results")
    if not isinstance(results, list):
        raise ProviderError("response_invalid", "HubSpot answered without a pipeline list.")
    for pipeline in results:
        if isinstance(pipeline, Mapping) and str(pipeline.get("id")) == pipeline_id:
            return dict(pipeline)
    raise ProviderError(
        "locator_not_found",
        "This portal has no deal pipeline with that ID.",
        status=200,
    )


def verified_portal_id(transport: Transport, token: str) -> str:
    """The portal this credential belongs to, or ``""`` when it cannot be read.

    The account-details endpoint declares the ``oauth`` scope. A private app
    token usually does not carry it, so a refusal here is normal and is not
    allowed to fail a read: the locator's own portal (or, without one, the
    record's API URL) carries the citation instead.
    """

    try:
        payload = _send(transport, "GET", ACCOUNT_DETAILS_PATH, token=token)
    except ProviderError:
        return ""
    portal = str(payload.get("portalId") or "").strip()
    return portal if _PORTAL_ID.match(portal) else ""


def _parse_ms(value: Any) -> int | None:
    """Epoch milliseconds from a HubSpot date property (epoch string or ISO).

    ``hs_lastmodifieddate`` is documented as a date property and is returned as
    an ISO string by the search API, while older payloads carry epoch
    milliseconds. Both shapes are read here so a record's own time is never
    confused with the time we read it.
    """

    text = str(value or "").strip()
    if not text:
        return None
    try:
        number = int(float(text))
    except (TypeError, ValueError):
        number = 0
    if number > 0:
        return number
    parsed = _parse_iso(text)
    if parsed is None:
        return None
    return int(parsed.timestamp() * 1000)


def _modified_ms(properties: Mapping[str, Any], record: Mapping[str, Any]) -> int | None:
    """The record's modification time in epoch milliseconds, if it has one."""

    for source in (properties.get("hs_lastmodifieddate"), record.get("updatedAt")):
        value = _parse_ms(source)
        if value is not None:
            return value
    return None


def _parse_iso(value: str) -> datetime | None:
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


def _text_for(properties: Mapping[str, Any], record: Mapping[str, Any]) -> str:
    lines = []
    for label, key in (
        ("Deal", "dealname"),
        ("Pipeline", "pipeline"),
        ("Stage", "dealstage"),
        ("Amount", "amount"),
        ("Close date", "closedate"),
    ):
        value = str(properties.get(key) or "").strip()
        if value:
            lines.append(f"{label}: {value}")
    modified = _modified_ms(properties, record)
    if modified is not None:
        moment = datetime.fromtimestamp(modified / 1000, tz=timezone.utc)
        lines.append(f"Last modified: {moment.isoformat()}")
    body = "\n".join(lines)
    if len(body) > MAX_TEXT_CHARS:
        body = body[:MAX_TEXT_CHARS] + f"\n\n[text truncated at {MAX_TEXT_CHARS} characters]"
    return body


def record_url(record_id: str, portal_id: str) -> str:
    """A citation that opens the deal, or the record's own API URL.

    ``portal_id`` is either verified upstream or written by the operator into the
    locator. This function never invents one: with no portal it returns the
    documented API read of exactly this record, which is the same portal the
    credential belongs to and is never a made-up page.
    """

    if portal_id:
        return fixed_url(
            HUBSPOT_APP_ORIGIN, f"/contacts/{portal_id}/record/0-3/{record_id}"
        )
    return fixed_url(HUBSPOT_ORIGIN, f"/crm/v3/objects/0-3/{record_id}")


def _record_url(record: Mapping[str, Any], portal_id: str) -> str:
    """A stable address for the record: the one HubSpot reports, else a real link."""

    reported = str(record.get("url") or "").strip()
    if reported.startswith("https://"):
        return reported
    return record_url(str(record.get("id") or ""), portal_id)


def _int_or_none(value: Any, label: str) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProviderError("cursor_invalid", f"The reading checkpoint's {label} is not a number.")
    return int(value)


def pull_page(
    locator: str,
    token: str,
    cursor: Mapping[str, Any] | None = None,
    *,
    transport: Transport | None = None,
    limit: int = DEFAULT_LIMIT,
) -> PullPage:
    """One page of deals in the pipeline, plus the checkpoint for the next call.

    Cursor fields, all of them the walk's own state:

    ``watermark_ms``  committed lower bound for the NEXT walk (None = unbounded)
    ``floor_ms``      this walk's lower bound, fixed at its first call
    ``floor_set``     distinguishes "no bound" from "this walk has not started"
    ``after``         HubSpot's continuation token INSIDE this walk's query
    ``walk_results``  provider rows traversed so far in this walk (the 10k guard)
    ``portal_id``     the citation portal, once verified or taken from the locator
    """

    portal_in_locator, pipeline_id = split_locator(locator)
    credential = str(token or "").strip()
    if not credential:
        raise ProviderError("token_missing", "Add a HubSpot credential to read this pipeline.")
    if limit < 1 or limit > SEARCH_LIMIT_MAX:
        raise ValueError(f"hubspot limit must be 1..{SEARCH_LIMIT_MAX}")

    state = coerce_cursor(cursor)
    after = str(state.get("after") or "") or None
    watermark = _int_or_none(state.get("watermark_ms"), "watermark")
    walk_results = _int_or_none(state.get("walk_results"), "traversal count") or 0
    floor_set = state.get("floor_set")
    if floor_set is not None and not isinstance(floor_set, bool):
        raise ProviderError("cursor_invalid", "The reading checkpoint's bound flag is not a boolean.")
    floor = _int_or_none(state.get("floor_ms"), "lower bound")
    if floor_set and floor is None and state.get("floor_ms") not in (None, ""):
        raise ProviderError("cursor_invalid", "The reading checkpoint's lower bound is not a number.")
    cached_portal = str(state.get("portal_id") or "").strip()
    if cached_portal and not _PORTAL_ID.match(cached_portal):
        cached_portal = ""

    starting_walk = not after and not floor_set
    if not starting_walk and not floor_set:
        # A continuation without a recorded bound flag is a checkpoint this
        # adapter cannot interpret; refuse before any provider call rather than
        # guess whether the walk was bounded.
        raise ProviderError(
            "cursor_invalid", "The reading checkpoint does not say where its walk started."
        )

    client = transport or current_transport()
    _known_pipeline(client, credential, pipeline_id)

    portal_id = portal_in_locator or cached_portal
    if not portal_id:
        portal_id = verified_portal_id(client, credential)
    if portal_in_locator and not cached_portal:
        # A declared portal is a claim about the credential's own account; when
        # the account is readable, a disagreement is refused rather than cited.
        verified = verified_portal_id(client, credential)
        if verified and verified != portal_in_locator:
            raise ProviderError(
                "locator_not_found",
                "That portal ID is not the portal this credential belongs to.",
                status=200,
            )

    if starting_walk:
        floor = watermark
        floor_set = True

    filters: list[dict[str, str]] = [
        {"propertyName": "pipeline", "operator": "EQ", "value": pipeline_id}
    ]
    if floor is not None:
        filters.append(
            {
                "propertyName": "hs_lastmodifieddate",
                "operator": "GTE",
                "value": str(floor),
            }
        )
    body: dict[str, Any] = {
        "filterGroups": [{"filters": filters}],
        "sorts": [{"propertyName": "hs_lastmodifieddate", "direction": "ASCENDING"}],
        "properties": list(PROPERTIES),
        "limit": limit,
    }
    if after:
        body["after"] = after

    payload = _send(client, "POST", SEARCH_PATH, token=credential, body=body)
    results = payload.get("results")
    if not isinstance(results, list):
        raise ProviderError("response_invalid", "HubSpot answered without a result list.")

    walk_results += len(results)
    items: list[SourceItem] = []
    newest = watermark if watermark is not None else None
    for record in results:
        if not isinstance(record, Mapping):
            continue
        properties = record.get("properties")
        if not isinstance(properties, Mapping):
            properties = {}
        record_id = str(record.get("id") or "").strip()
        if not record_id:
            continue
        modified = _modified_ms(properties, record)
        if modified is None:
            # Without the provider's own time the item cannot be placed in the
            # order this adapter promises, so it is a provider shape fault.
            raise ProviderError(
                "response_invalid", "A HubSpot deal arrived without a modification time."
            )
        newest = modified if newest is None else max(newest, modified)
        title = str(properties.get("dealname") or "").strip() or f"Deal {record_id}"
        items.append(
            SourceItem(
                external_id=record_id,
                title=title[:200],
                text=_text_for(properties, record),
                url=_record_url(record, portal_id),
                changed_at=datetime.fromtimestamp(modified / 1000, tz=timezone.utc),
            )
        )

    paging = payload.get("paging")
    following = ""
    if isinstance(paging, Mapping):
        next_page = paging.get("next")
        if isinstance(next_page, Mapping):
            following = str(next_page.get("after") or "").strip()

    if following and walk_results >= WALK_RESULT_CAP:
        # The documented per-query cap. Do not send the request that would be
        # refused: everything up to ``newest`` has been read in ascending order,
        # so the walk restarts from there (boundary millisecond included).
        restart_floor = newest if newest is not None else floor
        committed = restart_floor
        if committed is not None:
            committed = max(0, committed - REWIND_MS)
        return PullPage(
            items=tuple(items),
            cursor={
                "portal_id": portal_id,
                "watermark_ms": committed,
                "floor_ms": restart_floor,
                "floor_set": True,
                "after": "",
                "walk_results": 0,
            },
            has_more=True,
        )

    if following:
        return PullPage(
            items=tuple(items),
            cursor={
                "portal_id": portal_id,
                "watermark_ms": watermark,
                "floor_ms": floor,
                "floor_set": True,
                "after": following,
                "walk_results": walk_results,
            },
            has_more=True,
        )

    committed = newest
    if committed is not None:
        committed = max(0, committed - REWIND_MS)
    return PullPage(
        items=tuple(items),
        cursor={
            "portal_id": portal_id,
            "watermark_ms": committed,
            "floor_ms": None,
            "floor_set": False,
            "after": "",
            "walk_results": 0,
        },
        has_more=False,
    )


__all__ = [
    "ACCOUNT_DETAILS_PATH",
    "DEFAULT_LIMIT",
    "HUBSPOT_APP_ORIGIN",
    "HUBSPOT_ORIGIN",
    "MAX_TEXT_CHARS",
    "PIPELINES_PATH",
    "PROPERTIES",
    "REWIND_MS",
    "SEARCH_LIMIT_MAX",
    "SEARCH_PATH",
    "WALK_RESULT_CAP",
    "pull_page",
    "record_url",
    "split_locator",
    "validate_locator",
    "verified_portal_id",
]
