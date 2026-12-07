"""Ask the organization's own model for other ways to ask about a page.

A page's title is written for a reader who already knows the subject. Tending
wants the phrases a colleague would actually type, so it asks the organization's
configured simple model, over the same OpenAI-shaped endpoint the completion
port resolves.

Three properties matter more than the prompt:

* **No ambient model.** If the workspace has no provider, the phraser refuses.
  It never falls back to a process key or a default model, so an unconfigured
  tenant costs nothing and offline tests are deterministic.
* **Strict output.** The model's answer is parsed as JSON and filtered: only the
  slugs it was given, only strings, only four phrases, each cleaned and bounded.
  Anything else is dropped, and an unparseable answer is a refusal, never empty
  phrasing presented as success.
* **Bounded request.** Titles and excerpts are truncated before they leave the
  process, and the HTTP call has its own timeout.

The transport is injectable, so the whole path is tested without a network.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .contracts import PhrasingRequest, PhrasingResult, PhrasingUnavailableError
from .dreaming_config import DreamingSettings, read_dreaming_settings
from .model_resolution import resolve_completion_endpoint

_MAX_RETURNED_PHRASES_PER_PAGE = 4
_MAX_PHRASE_CHARS = 80
_MAX_TITLE_CHARS = 140
_MAX_EXCERPT_CHARS = 600
_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)

_PHRASER_INSTRUCTIONS = (
    "You generate alternative natural questions or search phrasings people use "
    "to find Company Brain wiki pages. Return ONLY a JSON object mapping each "
    "requested page slug to a JSON array of 2 to 4 short phrases (each under 80 "
    "characters, no punctuation-only noise, no commentary, no markdown fences). "
    "Use only the exact slugs provided in the user message."
)

#: ``transport(url, headers, payload, timeout) -> (status_code, response_text)``.
Transport = Callable[[str, Mapping[str, str], Mapping[str, Any], float], tuple[int, str]]


def extract_phrases_json(raw_text: str, allowed_slugs: set[str]) -> dict[str, list[str]]:
    """The model's answer as usable phrases, or a refusal naming what was wrong."""

    text = str(raw_text or "").strip()
    if not text:
        raise PhrasingUnavailableError("phrasing model returned empty output")
    candidate = text
    match = _JSON_OBJECT_RE.search(text)
    if match is not None:
        candidate = match.group(0)
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise PhrasingUnavailableError(f"phrasing model returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, Mapping):
        raise PhrasingUnavailableError("phrasing model output must be a JSON object")
    cleaned: dict[str, list[str]] = {}
    for slug, values in parsed.items():
        slug_text = str(slug or "").strip()
        if slug_text not in allowed_slugs:
            continue
        if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
            continue
        phrases = [
            " ".join(str(item or "").split())[:_MAX_PHRASE_CHARS]
            for item in values
            if isinstance(item, str) and str(item).strip()
        ]
        phrases = [phrase for phrase in phrases if phrase]
        if phrases:
            cleaned[slug_text] = phrases[:_MAX_RETURNED_PHRASES_PER_PAGE]
    return cleaned


def _payload(pages: Sequence[PhrasingRequest]) -> dict[str, Any]:
    page_payload = [
        {
            "slug": str(page.slug),
            "title": str(page.title or "")[:_MAX_TITLE_CHARS],
            "excerpt": str(page.text or "")[:_MAX_EXCERPT_CHARS],
        }
        for page in pages
    ]
    user_prompt = (
        "Generate 2 to 4 alternate search phrasings per page as a JSON object keyed by slug.\n"
        f"Pages:\n{json.dumps(page_payload, ensure_ascii=False)}"
    )
    return {
        "messages": [
            {"role": "system", "content": _PHRASER_INSTRUCTIONS},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0,
        "max_tokens": 900,
    }


def phrase_pages(
    organization_id: uuid.UUID | str,
    pages: Sequence[PhrasingRequest],
    *,
    settings: DreamingSettings | None = None,
    transport: Transport | None = None,
    using: str | None = None,
) -> PhrasingResult:
    """Other ways of asking about each page, or :class:`PhrasingUnavailableError`."""

    if not pages:
        return PhrasingResult(phrases={}, model_turns=0)
    resolved_settings = settings or read_dreaming_settings()
    if not resolved_settings.phraser_enabled:
        raise PhrasingUnavailableError("page phrasing is switched off for this workspace")

    endpoint, reason = resolve_completion_endpoint(organization_id, using=using)
    if endpoint is None:
        raise PhrasingUnavailableError(reason or "no model is configured for phrasing")

    url = f"{endpoint.base_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {endpoint.api_key}",
        "Content-Type": "application/json",
    }
    body = dict(_payload(pages), model=endpoint.model)
    send = transport or _http_transport
    try:
        status, text = send(
            url, headers, body, float(resolved_settings.phraser_timeout_seconds)
        )
    except Exception as exc:  # noqa: BLE001 - a transport fault is a typed refusal
        raise PhrasingUnavailableError(
            f"phrasing model run failed: {type(exc).__name__}"
        ) from exc
    if status < 200 or status >= 300:
        raise PhrasingUnavailableError(f"phrasing model returned HTTP {status}")

    content = _message_content(text)
    if not content:
        raise PhrasingUnavailableError("phrasing model returned no message content")
    allowed = {str(page.slug) for page in pages}
    phrases = extract_phrases_json(content, allowed)
    if not phrases:
        raise PhrasingUnavailableError("phrasing model returned no usable phrases")
    return PhrasingResult(phrases=phrases, model_turns=1)


def _message_content(raw: str) -> str:
    """The assistant's text from an OpenAI-shaped response body."""

    try:
        parsed = json.loads(str(raw or "{}"))
    except json.JSONDecodeError as exc:
        raise PhrasingUnavailableError(
            f"phrasing model response was not JSON: {exc}"
        ) from exc
    if not isinstance(parsed, Mapping):
        raise PhrasingUnavailableError("phrasing model response was not a JSON object")
    choices = parsed.get("choices")
    if not isinstance(choices, Sequence) or not choices:
        raise PhrasingUnavailableError("phrasing model response carried no choices")
    first = choices[0]
    if not isinstance(first, Mapping):
        raise PhrasingUnavailableError("phrasing model choice was malformed")
    message = first.get("message")
    if not isinstance(message, Mapping):
        return ""
    return str(message.get("content") or "")


def _http_transport(
    url: str,
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
    timeout: float,
) -> tuple[int, str]:
    import httpx

    response = httpx.post(url, headers=dict(headers), json=dict(payload), timeout=timeout)
    return int(response.status_code), str(response.text or "")


__all__ = ["Transport", "extract_phrases_json", "phrase_pages"]
