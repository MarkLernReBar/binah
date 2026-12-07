"""Read a public Slack channel's history, newest first, with a watermark.

What this adapter can and cannot see, stated here because the product has to
state it too:

* **Public, unshared channels only, and the check is affirmative.** The locator
  is a channel ID beginning with ``C``. A ``D`` (direct message) or ``G``
  (private/legacy group) identifier is refused before any request. A ``C``
  identifier is then checked against the channel's OWN metadata from
  ``conversations.info``: the response must affirmatively say the channel is not
  private, not a DM, not a multi-party DM, not a private group, not shared with
  another workspace and not org-shared. A field Slack omits is NOT read as
  "fine"; a channel whose metadata does not affirmatively establish
  public-and-unshared is refused, because the difference between "the workspace
  consented to share a channel" and "someone pasted a private identifier" is
  exactly that evidence. A channel the token's app is not a member of is refused
  as ``not_member`` before any history is requested.
* **New messages, not old edits.** ``conversations.history`` returns messages
  between ``oldest`` and now. Slack offers no modified-since feed, so an edit to
  a message older than the last sync's watermark is invisible here, and a message
  deleted after it was read leaves the proposal it already produced. Both are
  provider limitations, documented in ``providers/README.md`` rather than papered
  over.
* **The watermark is the newest ``ts`` delivered.** The next sync asks for
  ``oldest = watermark`` (exclusive), so a message is delivered once. A walk that
  is interrupted resumes from Slack's own ``cursor``, which is stored beside the
  watermark; both live in the cursor this package returns.
* **``has_more`` without a cursor is a refusal, never "finished".** Slack's
  ``has_more`` says the provider holds more history; ``next_cursor`` says where.
  A response with ``has_more: true`` and no usable cursor cannot reach the rest
  of the channel, and reading it as the end of history would silently drop every
  message after this page while reporting a successful sync. It is raised as
  ``response_invalid``, so the page is not committed and the next run retries it.

Documented facts this module relies on (``docs.slack.dev``):

* ``GET https://slack.com/api/conversations.history`` — arguments ``channel``,
  ``cursor``, ``limit`` (maximum 999, default 100), ``oldest``, ``latest``;
  response ``messages`` (newest first), ``has_more``,
  ``response_metadata.next_cursor``; ``ok: false`` plus ``error`` on refusal.
* ``GET https://slack.com/api/conversations.info`` — ``channel``, returns the
  channel object including ``is_private``, ``is_im``, ``is_mpim``, ``is_group``,
  ``is_ext_shared``, ``is_org_shared``, ``is_pending_ext_shared``, ``is_shared``,
  ``is_member``.
* ``POST https://slack.com/api/auth.test`` — no scopes required, returns the
  workspace ``url`` used to build a message permalink.
* Tier 3, 50+ requests per minute; ``ratelimited`` says to read ``Retry-After``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from .contracts import ProviderError, PullPage, SourceItem, coerce_cursor
from .http import DEFAULT_TIMEOUT_SECONDS, Transport, current_transport, fixed_url

#: The only origin this adapter will ever talk to.
SLACK_ORIGIN = "https://slack.com"

#: Documented maximum page size. Slack recommends no more than 200.
HISTORY_LIMIT_MAX = 999
DEFAULT_LIMIT = 200

#: Longest text carried into one item. Truncation is labelled in the text.
MAX_TEXT_CHARS = 50_000

#: Channel events that carry no content worth proposing as knowledge.
SYSTEM_SUBTYPES = frozenset(
    {
        "channel_archive",
        "channel_convert_to_private",
        "channel_convert_to_public",
        "channel_join",
        "channel_leave",
        "channel_name",
        "channel_posting_permissions",
        "channel_purpose",
        "channel_topic",
        "channel_unarchive",
        "group_archive",
        "group_join",
        "group_leave",
        "group_name",
        "group_purpose",
        "group_topic",
        "group_unarchive",
        "bot_add",
        "bot_remove",
    }
)

_CHANNEL_ID = re.compile(r"^C[A-Z0-9]{6,24}$")
_PRIVATE_OR_DM_ID = re.compile(r"^[DG][A-Z0-9]{6,24}$")
_ARCHIVE_URL = re.compile(r"/archives/([CGD][A-Z0-9]{6,24})")
_CHANNEL_PARAM = re.compile(r"[?&]channel=([CGD][A-Z0-9]{6,24})")
_TOO_MANY_SPACES = re.compile(r"\s+")

_MESSAGES = "messages"
_OK = "ok"


def validate_locator(locator: str) -> str:
    """A public channel ID, or a refusal saying what to paste instead.

    A pasted ``https://<workspace>.slack.com/archives/C…/p…`` link is reduced to
    its channel ID because that is the identifier the API actually takes. A
    channel *name* is refused: resolving one needs a second, differently scoped
    call and can silently match the wrong channel.

    A channel *name* and a channel ID are not distinguishable in lower case
    (``general`` upper-cases to a G-prefixed token, which is the shape of a
    private group ID), so only an all-upper-case token is read as an ID. Anything
    containing a lower-case letter is answered with "paste the ID" rather than
    guessed at in either direction.
    """

    raw = str(locator or "").strip()
    if not raw:
        raise ProviderError("locator_invalid", "Paste the channel ID, such as C0123456789.")
    if "://" in raw or raw.startswith("slack://"):
        match = _ARCHIVE_URL.search(raw) or _CHANNEL_PARAM.search(raw)
        if not match:
            raise ProviderError(
                "locator_unsupported",
                "That link does not name a channel. Use the channel's archives link.",
            )
        raw = match.group(1)
    candidate = raw.lstrip("#").strip()
    if not candidate:
        raise ProviderError("locator_invalid", "Paste the channel ID, such as C0123456789.")
    if _PRIVATE_OR_DM_ID.match(candidate):
        raise ProviderError(
            "locator_not_public",
            "Direct messages and private channels cannot be connected.",
        )
    if not _CHANNEL_ID.match(candidate):
        raise ProviderError(
            "locator_invalid",
            "Paste the channel's ID from Slack; it is upper case and starts with C.",
        )
    return candidate


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/json"}


def _call(transport: Transport, method: str, path: str, *, token: str, params=None,
          form=None) -> dict[str, Any]:
    """One Slack Web API call, with its refusals mapped to stable codes."""

    url = fixed_url(SLACK_ORIGIN, path)
    response = transport.request(
        method,
        url,
        headers=_headers(token),
        params=params,
        form=form,
        timeout=DEFAULT_TIMEOUT_SECONDS,
    )
    retry_after = response.retry_after()
    if response.status == 429:
        raise ProviderError(
            "rate_limited",
            "Slack rate limited this read.",
            status=response.status,
            retry_after=retry_after,
        )
    if response.status >= 500:
        raise ProviderError(
            "provider_unavailable",
            "Slack is not answering normally.",
            status=response.status,
            retry_after=retry_after,
        )
    payload = response.json()
    if not isinstance(payload, Mapping):
        raise ProviderError(
            "response_invalid", "Slack answered with an unexpected shape.", status=response.status
        )
    if payload.get(_OK) is True:
        return dict(payload)
    if payload.get(_OK) is False:
        raise _error_for(str(payload.get("error") or ""), response.status, retry_after)
    raise ProviderError(
        "response_invalid", "Slack answered without an ok field.", status=response.status
    )


def _error_for(error: str, status: int, retry_after: float | None) -> ProviderError:
    """Slack's documented error names, mapped to the code a caller acts on."""

    if error == "ratelimited":
        return ProviderError(
            "rate_limited", "Slack rate limited this read.", status=status, retry_after=retry_after
        )
    if error in {"invalid_auth", "not_authed", "no_permission", "not_allowed_token_type"}:
        return ProviderError("token_invalid", "Slack rejected the credential.", status=status)
    if error in {"token_expired", "token_revoked", "account_inactive"}:
        return ProviderError("token_expired", "The Slack credential is no longer valid.", status=status)
    if error == "missing_scope":
        return ProviderError(
            "insufficient_scope", "The credential needs the channel history read scope.", status=status
        )
    if error in {"channel_not_found", "access_denied"}:
        return ProviderError("locator_not_found", "Slack has no such public channel.", status=status)
    if error in {"not_in_channel", "channel_is_limited_access"}:
        return ProviderError(
            "not_member", "The credential's app is not a member of this channel.", status=status
        )
    if error == "invalid_cursor":
        return ProviderError(
            "cursor_expired", "Slack no longer accepts that page cursor.", status=status
        )
    if error in {"invalid_ts_oldest", "invalid_ts_latest", "invalid_arguments", "invalid_arg_name"}:
        return ProviderError("invalid_request", "Slack refused the request's arguments.", status=status)
    if error in {"service_unavailable", "internal_error", "fatal_error", "request_timeout"}:
        return ProviderError(
            "provider_unavailable", "Slack is not answering normally.", status=status,
            retry_after=retry_after,
        )
    return ProviderError(
        "provider_unavailable",
        f"Slack refused the request ({error or 'no error name'}).",
        status=status,
        retry_after=retry_after,
    )


def _workspace_url(transport: Transport, token: str) -> str:
    """The workspace base URL used to build a permalink, or the app redirect."""

    payload = _call(transport, "POST", "/api/auth.test", token=token, form={})
    url = str(payload.get("url") or "").strip()
    if url.startswith("https://") and url.endswith("/"):
        return url
    return ""


#: Channel object fields that mean this is not a channel of this workspace at
#: all. A true value is answered as "that kind of item cannot be connected".
_NOT_A_CHANNEL: tuple[tuple[str, str], ...] = (
    ("is_im", "a direct message"),
    ("is_mpim", "a multi-party direct message"),
)

#: Fields that must be present AND false for the channel to be public and
#: unshared. A missing field proves nothing, so it is a refusal too.
_MUST_BE_FALSE: tuple[tuple[str, str], ...] = (
    ("is_private", "a private channel"),
    ("is_group", "a private group"),
    ("is_ext_shared", "shared with an external workspace"),
    ("is_org_shared", "an org-wide shared channel"),
    ("is_pending_ext_shared", "awaiting an external share"),
    ("is_shared", "a shared channel"),
)


def _affirmative_public_channel(info: Mapping[str, Any]) -> tuple[str, str]:
    """``(code, reason)``: why this metadata does not prove a public channel, or ``("", "")``.

    Every field is read from ``conversations.info``. The rule is affirmative: a
    value that is missing, null or not a boolean proves nothing, and a channel
    that cannot be proven public and unshared is not connected. "Unshared" is the
    conservative reading of org-wide: a channel shared with other workspaces
    (``is_org_shared``, ``is_ext_shared``) is not one workspace's to share, even
    inside the same Enterprise Grid org.
    """

    if info.get("id") and not _CHANNEL_ID.match(str(info.get("id"))):
        return "locator_invalid", "the channel id is not a public channel id"
    for field, description in _NOT_A_CHANNEL:
        if info.get(field) is True:
            return "locator_unsupported", f"the channel is {description} ({field})"
        if field in info and not isinstance(info.get(field), bool):
            return "locator_unsupported", f"Slack reported {field} as a non-boolean value"
    for field, description in _MUST_BE_FALSE:
        value = info.get(field)
        if value is None:
            return (
                "locator_not_public",
                f"Slack did not report {field}, so it cannot be confirmed unshared",
            )
        if not isinstance(value, bool):
            return "locator_not_public", f"Slack reported {field} as a non-boolean value"
        if value is True:
            return "locator_not_public", f"the channel is {description} ({field})"
    return "", ""


def _assert_public_channel(transport: Transport, channel: str, token: str) -> dict[str, Any]:
    """Refuse anything Slack's own metadata does not affirm is public and unshared."""

    payload = _call(
        transport, "GET", "/api/conversations.info", token=token, params={"channel": channel}
    )
    info = payload.get("channel")
    if not isinstance(info, Mapping):
        raise ProviderError("response_invalid", "Slack answered without channel details.")
    code, reason = _affirmative_public_channel(info)
    if code:
        raise ProviderError(code, f"Refused: {reason}.", status=200)
    if info.get("is_member") is False:
        raise ProviderError(
            "not_member",
            "The credential's app is not a member of this channel.",
            status=200,
        )
    return dict(info)


def _timestamp(raw: Any) -> float | None:
    try:
        value = float(str(raw))
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return value


def _changed_at(message: Mapping[str, Any]) -> datetime:
    """When the provider says the message changed: its edit time, else its post time."""

    edited = message.get("edited")
    if isinstance(edited, Mapping):
        edited_ts = _timestamp(edited.get("ts"))
        if edited_ts is not None:
            return datetime.fromtimestamp(edited_ts, tz=timezone.utc)
    posted = _timestamp(message.get("ts"))
    if posted is None:
        raise ProviderError("response_invalid", "A Slack message arrived without a timestamp.")
    return datetime.fromtimestamp(posted, tz=timezone.utc)


def _message_text(message: Mapping[str, Any]) -> str:
    """The message body, including the fallback text a bot attachment carries."""

    parts: list[str] = []
    text = str(message.get("text") or "").strip()
    if text:
        parts.append(text)
    for attachment in message.get("attachments") or []:
        if isinstance(attachment, Mapping):
            fallback = str(attachment.get("fallback") or attachment.get("text") or "").strip()
            if fallback:
                parts.append(fallback)
    for shared in message.get("files") or []:
        if isinstance(shared, Mapping):
            name = str(shared.get("title") or shared.get("name") or "").strip()
            if name:
                parts.append(f"[file] {name}")
    body = "\n\n".join(dict.fromkeys(parts))
    if len(body) > MAX_TEXT_CHARS:
        body = body[:MAX_TEXT_CHARS] + f"\n\n[text truncated at {MAX_TEXT_CHARS} characters]"
    return body


def _title(text: str, ts: str) -> str:
    """A short, readable title for one message.

    A message has no title of its own, so one is taken from its first line. When
    that line opens with a "headline: detail" shape — common in channel posts and
    status updates — the headline is the title; otherwise the first line is
    folded and shortened. The full text is always the item's body, so nothing is
    lost by shortening the title.
    """

    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    folded = _TOO_MANY_SPACES.sub(" ", first)
    if not folded:
        return f"Message {ts}"
    head, separator, _detail = folded.partition(":")
    if separator and 12 <= len(head.strip()) <= 80:
        folded = head.strip()
    return folded[:120] + ("…" if len(folded) > 120 else "")


def _permalink(workspace: str, channel: str, ts: str) -> str:
    """A permalink to one message, from the workspace URL ``auth.test`` reports."""

    dotted = ts.replace(".", "")
    if workspace:
        return f"{workspace}archives/{channel}/p{dotted}"
    return fixed_url(SLACK_ORIGIN, "/app_redirect", {"channel": channel})


def _is_content_message(message: Mapping[str, Any]) -> bool:
    if message.get("type") not in (None, "message"):
        return False
    subtype = message.get("subtype")
    if subtype in SYSTEM_SUBTYPES:
        return False
    if subtype in {"message_deleted", "tombstone"}:
        return False
    return True


def pull_page(
    locator: str,
    token: str,
    cursor: Mapping[str, Any] | None = None,
    *,
    transport: Transport | None = None,
    limit: int = DEFAULT_LIMIT,
) -> PullPage:
    """One page of channel history, plus the checkpoint for the next call.

    The walk runs backwards from now to the watermark. ``cursor['latest']`` is
    the newest ``ts`` delivered so far; ``cursor['next']`` is Slack's page cursor
    for an unfinished walk and ``cursor['walk']`` is that walk's floor, so
    continuing a walk never narrows it.

    ``has_more`` is Slack's own statement that more history exists. It is passed
    through as ``True`` only together with a cursor that can reach the rest; when
    Slack says there is more and provides no cursor, this call raises instead of
    reporting a finished read (see the module docstring).
    """

    channel = validate_locator(locator)
    credential = str(token or "").strip()
    if not credential:
        raise ProviderError("token_missing", "Add a Slack credential to read this channel.")
    state = coerce_cursor(cursor)
    if limit < 1 or limit > HISTORY_LIMIT_MAX:
        raise ValueError(f"slack limit must be 1..{HISTORY_LIMIT_MAX}")

    next_cursor = str(state.get("next") or "") or None
    walk = str(state.get("walk") or "") or None
    latest = str(state.get("latest") or "") or None
    # A continued walk keeps the floor it started with; a fresh walk starts at
    # the newest timestamp already delivered, so nothing is read twice.
    floor = walk if next_cursor else latest

    client = transport or current_transport()
    workspace = _workspace_url(client, credential)
    _assert_public_channel(client, channel, credential)

    params: dict[str, str] = {"channel": channel, "limit": str(limit)}
    if floor:
        params["oldest"] = floor
    if next_cursor:
        params["cursor"] = next_cursor
    payload = _call(client, "GET", "/api/conversations.history", token=credential, params=params)

    raw_messages = payload.get(_MESSAGES)
    if not isinstance(raw_messages, list):
        raise ProviderError("response_invalid", "Slack answered without a message list.")

    items: list[SourceItem] = []
    newest = _timestamp(latest) or 0.0
    lowest = _timestamp(walk) if walk else None
    for message in raw_messages:
        if not isinstance(message, Mapping):
            continue
        ts = str(message.get("ts") or "").strip()
        stamp = _timestamp(ts)
        if stamp is None:
            continue
        newest = max(newest, stamp)
        lowest = stamp if lowest is None else min(lowest, stamp)
        if not _is_content_message(message):
            continue
        text = _message_text(message)
        if not text:
            continue
        items.append(
            SourceItem(
                external_id=f"{channel}:{ts}",
                title=_title(text, ts),
                text=text,
                url=_permalink(workspace, channel, ts),
                changed_at=_changed_at(message),
            )
        )

    metadata = payload.get("response_metadata")
    following = ""
    if isinstance(metadata, Mapping):
        following = str(metadata.get("next_cursor") or "").strip()
    has_more = payload.get("has_more")
    if has_more is not None and not isinstance(has_more, bool):
        raise ProviderError("response_invalid", "Slack answered with a non-boolean has_more.")
    if has_more and not following:
        # Reading this as "finished" would silently drop the rest of the channel.
        raise ProviderError(
            "response_invalid",
            "Slack reported more history without a page cursor; the read is incomplete.",
        )

    # A continued walk keeps the LOWEST timestamp delivered so far as its floor:
    # that is the point below which nothing has been read. Clearing it when the
    # walk ends is what makes the next run start at the watermark again.
    return PullPage(
        items=tuple(items),
        cursor={
            "latest": "" if newest <= 0 else f"{newest:.6f}",
            "walk": "" if (not has_more or lowest is None) else f"{lowest:.6f}",
            "next": following,
        },
        has_more=bool(has_more),
    )


__all__ = [
    "DEFAULT_LIMIT",
    "HISTORY_LIMIT_MAX",
    "MAX_TEXT_CHARS",
    "SLACK_ORIGIN",
    "SYSTEM_SUBTYPES",
    "pull_page",
    "validate_locator",
]
