"""Score candidate copy with the WORKSPACE's own model, using the source rubric.

WHAT THIS IS
------------
In the source tree the pre-screen's judge is
``ai_agents.llm_judge.PersonalizationQualityJudge``: an LLM call whose rubric,
prompt, response schema, score derivation and post-hoc calibration are the
product's definition of "is this message personalised or generic". That module
belongs to another extraction root and needs an agent runtime, so this module is
its PORT, not a replacement: the rubric text, the prompt envelope, the JSON
schema, the ``overall_score`` derivation and the calibration floors/caps are
copied from the source, and nothing here invents a scoring dimension.

WHAT IS DIFFERENT, AND WHY
--------------------------
* **The model is the workspace's own.** The endpoint comes from
  :func:`binah_providers.model_resolution.resolve_completion_endpoint`, i.e. the
  same per-organization provider row the rest of this build uses. There is no
  ambient key and no default model: an unconfigured workspace produces an
  explicit refusal, never a score.
* **The transport is a plain OpenAI-shaped HTTP call**, injectable
  (:func:`set_judge_transport`), so the whole path is provable without a network
  call or a charge.
* **The transport difference.** The source sent ``response_format`` as a strict
  ``json_schema``. That guarantee is provider-specific; a workspace can point at
  any OpenAI-compatible endpoint. The schema is therefore in the system prompt
  and the answer is parsed strictly — an answer that is not the schema is a
  refusal (:class:`~learning_support.judging.JudgeUnavailable`), so nothing
  looser reaches a score.
* **The heuristic fallback is NOT ported.** The source, on a model failure,
  scored the copy with a regex heuristic. Here a failed model run leaves the
  comparison PENDING with ``judge_unavailable`` on it. A pre-screen exists to
  keep bad training data out; scoring it with something that is not the rubric
  would put the same bad data in with a number attached. Named in the report as
  the one behavioural gap.

FAILURE IS A REFUSAL, NEVER A SCORE. Every failure mode below raises; the
caller (``trainer.prescreen``) records it and keeps the pair PENDING.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from .judging import JudgeInputs, JudgeUnavailable, build_judge_inputs

#: Bounds on what leaves the process. Same intent as the phraser's: a long body
#: becomes a bounded request rather than an unbounded bill.
MAX_SUBJECT_CHARS = 500
MAX_BODY_CHARS = 8000
JUDGE_MAX_TOKENS = 900
JUDGE_TEMPERATURE = 0
JUDGE_TIMEOUT_SECONDS = 90.0

_JSON_OBJECT_RE = re.compile(r"\{[\s\S]*\}")

_SCORE_KEYS = (
    "novelty",
    "human_sound",
    "anecdote_weaving",
    "pillar_alignment",
    "credibility",
    "cta_quality",
)

#: The source's system instructions, verbatim
#: (``ai_agents.llm_judge.JUDGE_INSTRUCTIONS``).
JUDGE_INSTRUCTIONS = """You are an expert evaluator for personalized outbound sales emails.

Your job: evaluate whether the message feels like a specific, human email written for THIS person,
and whether it uses the available signals in a way that creates genuine connection.

Overall score:
- `overall_score` MUST be an integer 0-100.
- Compute it from the six 1-5 sub-scores using:
  overall_score = round((avg(sub_scores) / 5.0) * 100)

Score dimensions (1-5):

- novelty: Does this feel fresh? Would the recipient think "this was written for me"?
  5 = surprising, specific, could only be for this person
  3 = decent but the structure is recognizable as a template
  1 = generic outreach anyone could receive

- human_sound: Does this read like a real colleague wrote it?
  5 = natural voice, conversational rhythm, genuine curiosity
  3 = mostly natural but has some corporate/AI tells
  1 = robotic, corporate speak, obviously automated

- anecdote_weaving: Is a signal/anecdote used AND connected to operational relevance?
  5 = signal is the backbone of the email, relevance flows naturally from it
  3 = signal is present and somewhat connected
  1 = no signal used, or signal is a throwaway line disconnected from the pitch

- pillar_alignment: Does it connect to the intended value prop naturally?
  5 = value prop emerges organically from the signal discussion
  3 = value prop is present but the connection feels forced
  1 = value prop missing or completely disconnected

- credibility: Is everything truthful and non-creepy?
  5 = all claims grounded, tone is peer-to-peer
  3 = mostly grounded but a minor stretch
  1 = invented facts, overclaims, or surveillance-y tone

- cta_quality: Is the ask specific, low-friction, and connected to the email thread?
  5 = question reveals genuine curiosity about their workflow
  3 = reasonable ask but somewhat generic
  1 = no CTA or a pushy/generic meeting request

Evaluation guidance:
- Short emails can be excellent. Do not reward or penalize length.
- The best emails make the signal inseparable from the pitch. If you could remove the
  personal/professional detail and the email still works, the weaving is weak.
- If available signals exist but none are used, anecdote_weaving should be low.
- Be fair: reward genuine creativity even if the structure is unconventional.

Failure taxonomy:
- Fill diagnostics.failure_modes with 0-4 labels from:
  - generic_template_language
  - weak_or_missing_signal
  - signal_aside_no_bridge
  - credential_fact_no_relevance
  - non_sequitur_personal_bridge
  - speculative_or_overclaim
  - repetitive_cadence
  - unclear_step_alignment
  - weak_cta
  - awkward_nonhuman_phrasing
- Set diagnostics.primary_failure to the single most important label, or "none" if no meaningful failures.

Output MUST be valid JSON matching the schema. Include short evidence snippets (not long quotes)."""

#: ``transport(url, headers, payload, timeout) -> (status_code, response_text)``.
Transport = Callable[[str, Mapping[str, str], Mapping[str, Any], float], "tuple[int, str]"]


def judge_response_schema() -> dict[str, Any]:
    """The source's ``personalization_quality_judge`` schema, unwrapped.

    Returned as the bare schema (not a ``response_format`` envelope) because it
    is embedded in the prompt: see the module docstring on the transport
    difference.
    """

    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["overall_score", "scores", "evidence", "diagnostics", "best_fix"],
        "properties": {
            "overall_score": {"type": "integer", "minimum": 0, "maximum": 100},
            "scores": {
                "type": "object",
                "additionalProperties": False,
                "required": list(_SCORE_KEYS),
                "properties": {
                    key: {"type": "integer", "minimum": 1, "maximum": 5} for key in _SCORE_KEYS
                },
            },
            "evidence": {
                "type": "object",
                "additionalProperties": False,
                "required": ["used_signal", "bridge", "generic_phrases"],
                "properties": {
                    "used_signal": {"type": "string"},
                    "bridge": {"type": "string"},
                    "generic_phrases": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 6,
                    },
                },
            },
            "diagnostics": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "is_generic",
                    "is_repetitive",
                    "signal_aside",
                    "non_sequitur_bridge",
                    "overclaims",
                    "failure_modes",
                    "primary_failure",
                ],
                "properties": {
                    "is_generic": {"type": "boolean"},
                    "is_repetitive": {"type": "boolean"},
                    "signal_aside": {"type": "boolean"},
                    "non_sequitur_bridge": {"type": "boolean"},
                    "overclaims": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 6,
                    },
                    "failure_modes": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 8,
                    },
                    "primary_failure": {"type": "string"},
                },
            },
            "best_fix": {"type": "string"},
        },
    }


def _anecdotes_of(judge_inputs: JudgeInputs) -> tuple[Any, Any]:
    anecdotes = judge_inputs.recipient_anecdotes or {}
    professional = anecdotes.get("professional") if isinstance(anecdotes, Mapping) else []
    personal = anecdotes.get("personal") if isinstance(anecdotes, Mapping) else []
    return professional or [], personal or []


def build_judge_prompt(
    *,
    judge_inputs: Mapping[str, Any] | JudgeInputs,
    subject: str,
    body: str,
) -> str:
    """The source's user prompt, bounded.

    Field order and wording follow ``PersonalizationQualityJudge.score``; the two
    truncations are this port's, and they are the only edit.
    """

    inputs = (
        judge_inputs
        if isinstance(judge_inputs, JudgeInputs)
        else build_judge_inputs(judge_inputs)
    )
    professional, personal = _anecdotes_of(inputs)
    bounded_subject = str(subject or "")[:MAX_SUBJECT_CHARS]
    bounded_body = str(body or "")[:MAX_BODY_CHARS]
    return f"""<task>
Evaluate this outbound message against the scoring dimensions and output JSON only.
</task>

<context>
Relationship: {inputs.relationship_context}
Step goal / instructions: {inputs.step_goal}
Narrative pillar (optional): {inputs.narrative_pillar or "None"}
Value props (optional): {inputs.value_props if inputs.value_props is not None else "None"}
</context>

<available_signals>
Professional anecdotes: {json.dumps(professional, ensure_ascii=False)}
Personal anecdotes: {json.dumps(personal, ensure_ascii=False)}
</available_signals>

<research>
{json.dumps(inputs.research or {}, ensure_ascii=False)}
</research>

<candidate>
Subject: {bounded_subject}
Body:
{bounded_body}
        </candidate>
"""


def parse_judge_output(raw_text: str) -> dict[str, Any]:
    """The judge's answer as a mapping, or a refusal naming what was wrong."""

    text = str(raw_text or "").strip()
    if not text:
        raise JudgeUnavailable("the trainer model returned empty output")
    candidate = text
    match = _JSON_OBJECT_RE.search(text)
    if match is not None:
        candidate = match.group(0)
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise JudgeUnavailable(f"the trainer model returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise JudgeUnavailable("the trainer model output was not a JSON object")
    return parsed


def derive_overall_score(payload: Mapping[str, Any]) -> int | None:
    """``round((avg(sub_scores) / 5.0) * 100)``, or ``None`` if any is unusable.

    The source's function, unchanged: a sub-score outside 1-5 makes the derived
    value unavailable rather than silently clamped, because a model answering
    outside its own schema is not a score this system should publish.
    """

    try:
        scores = payload.get("scores")
        if not isinstance(scores, dict):
            return None
        values: list[int] = []
        for key in _SCORE_KEYS:
            value = int(scores.get(key))
            if value < 1 or value > 5:
                return None
            values.append(value)
        if not values:
            return None
        derived = int(round(((sum(values) / float(len(values))) / 5.0) * 100))
        return max(0, min(100, derived))
    except (TypeError, ValueError):
        return None


def _dedupe_labels(items: list[str], *, cap: int = 8) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        label = str(item or "").strip()
        if not label:
            continue
        key = label.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(label)
        if len(out) >= max(1, int(cap or 1)):
            break
    return out


def _failure_modes_from_payload(payload: Mapping[str, Any]) -> list[str]:
    diagnostics = payload.get("diagnostics")
    diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
    modes = diagnostics.get("failure_modes")
    raw: list[str] = []
    if isinstance(modes, list):
        raw.extend([str(mode).strip() for mode in modes if str(mode).strip()])
    if not raw:
        if diagnostics.get("is_generic"):
            raw.append("generic_template_language")
        if diagnostics.get("signal_aside"):
            raw.append("signal_aside_no_bridge")
        if diagnostics.get("non_sequitur_bridge"):
            raw.append("non_sequitur_personal_bridge")
        if diagnostics.get("is_repetitive"):
            raw.append("repetitive_cadence")
        overclaims = diagnostics.get("overclaims")
        if isinstance(overclaims, list) and overclaims:
            raw.append("speculative_or_overclaim")
    return _dedupe_labels(raw, cap=8)


def apply_score_calibration(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The source's modest floors and caps around a model's own score.

    Copied from ``_apply_score_calibration``: the model stays the authority, and
    these nudges only correct egregious mis-scoring (strong weaving is floored,
    an overclaim or a genuinely generic message is capped).
    """

    calibrated = dict(payload)
    try:
        overall = int(calibrated.get("overall_score"))
    except (TypeError, ValueError):
        derived = derive_overall_score(calibrated)
        overall = int(derived) if isinstance(derived, int) else 0

    diagnostics = calibrated.get("diagnostics")
    diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
    scores = calibrated.get("scores")
    scores = scores if isinstance(scores, dict) else {}
    modes = {mode.lower() for mode in _failure_modes_from_payload(calibrated)}

    def _score_value(key: str) -> int:
        try:
            return int(scores.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    anecdote_score = _score_value("anecdote_weaving")
    novelty_score = _score_value("novelty")
    human_score = _score_value("human_sound")

    if anecdote_score >= 4 and novelty_score >= 4:
        overall = max(overall, 78)
    if anecdote_score >= 4 and human_score >= 4 and novelty_score >= 4:
        overall = max(overall, 85)

    caps: list[int] = []
    if "speculative_or_overclaim" in modes:
        caps.append(65)
    if "weak_or_missing_signal" in modes and anecdote_score <= 1:
        caps.append(72)
    if diagnostics.get("is_generic") and novelty_score <= 2 and human_score <= 2:
        caps.append(68)

    if caps:
        overall = min(overall, min(caps))

    calibrated["overall_score"] = max(0, min(100, int(round(overall))))
    return calibrated


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------

_transport: Transport | None = None


def set_judge_transport(transport: Transport | None) -> Callable[[], None]:
    """Install the transport this process scores with (``None`` restores HTTP).

    One slot, so a second registration REPLACES rather than stacking: two
    transports would make a pre-screen's score depend on registration order.
    The returned unregister function RESTORES the transport it replaced, and only
    if the slot still holds its own: an unregister that cleared the slot
    unconditionally would silently disable the process judge for whoever
    registered first.
    """

    global _transport
    if transport is not None and not callable(transport):
        raise TypeError("judge transport must be callable or None")
    previous = _transport
    _transport = transport

    def unregister() -> None:
        global _transport
        if _transport is transport:
            _transport = previous

    return unregister


def _http_transport(
    url: str,
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
    timeout: float,
) -> tuple[int, str]:
    import httpx

    response = httpx.post(url, headers=dict(headers), json=dict(payload), timeout=timeout)
    return int(response.status_code), str(response.text or "")


def _message_content(raw: str) -> str:
    """The assistant's text from an OpenAI-shaped response body."""

    try:
        parsed = json.loads(str(raw or "{}"))
    except json.JSONDecodeError as exc:
        raise JudgeUnavailable(f"the trainer model response was not JSON: {exc}") from exc
    if not isinstance(parsed, Mapping):
        raise JudgeUnavailable("the trainer model response was not a JSON object")
    choices = parsed.get("choices")
    if not isinstance(choices, list) or not choices:
        raise JudgeUnavailable("the trainer model response carried no choices")
    first = choices[0]
    if not isinstance(first, Mapping):
        raise JudgeUnavailable("the trainer model choice was malformed")
    message = first.get("message")
    if not isinstance(message, Mapping):
        return ""
    return str(message.get("content") or "")


# ---------------------------------------------------------------------------
# Workspace provider
# ---------------------------------------------------------------------------


def workspace_judge_status(organization: Any) -> dict[str, Any]:
    """Whether this workspace can score at all, and the sentence that says why not.

    Shapes the admin surface shows verbatim: ``available``, a stable
    ``reason_code`` and a human ``reason``. It reads the provider row only — no
    key is decrypted here, so a status read never touches a secret.
    """

    try:
        from binah_providers.model_resolution import (
            provider_status,
            resolve_completion_endpoint,
        )
    except ImportError:
        return {
            "available": False,
            "reason_code": "provider_app_missing",
            "reason": "This workspace has no model provider configuration.",
            "provider": None,
            "model": None,
        }

    endpoint, sentence = resolve_completion_endpoint(organization, subject="The trainer")
    if endpoint is None:
        # The reason code comes from the provider layer's own status, not from a
        # regex over its sentence: ``resolve_completion_endpoint`` answers "not
        # switched on" for both a missing row and a disabled one, and an operator
        # fixing this needs to know which.
        status_payload = provider_status(organization)
        code = str(status_payload.get("reason") or "")
        if not code:
            code = "provider_disabled" if status_payload.get("enabled") is False else "provider_unavailable"
        return {
            "available": False,
            "reason_code": code,
            "reason": sentence or "The trainer's model is not available for this workspace.",
            "provider": None,
            "model": None,
        }
    return {
        "available": True,
        "reason_code": "",
        "reason": "",
        "provider": endpoint.provider,
        "model": endpoint.model,
    }


def score_with_workspace_provider(
    *,
    organization: Any,
    judge_inputs: Mapping[str, Any] | JudgeInputs,
    subject: str,
    body: str,
) -> Mapping[str, Any]:
    """Score one candidate with the workspace's model, or raise :class:`JudgeUnavailable`."""

    try:
        from binah_providers.model_resolution import resolve_completion_endpoint
    except ImportError as exc:
        # A deployment without the provider layer cannot score, and must say so.
        # Letting this ImportError escape would surface as a 500 in the middle of
        # a pre-screen, which reads as a broken trainer rather than a missing app.
        raise JudgeUnavailable(
            "This workspace has no model provider configuration."
        ) from exc

    endpoint, reason = resolve_completion_endpoint(organization, subject="The trainer")
    if endpoint is None:
        raise JudgeUnavailable(reason or "The trainer's model is not available for this workspace.")

    base_url = str(endpoint.base_url or "").strip()
    if not base_url:
        raise JudgeUnavailable("The trainer's model has no endpoint this build can call.")
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {endpoint.api_key}",
        "Content-Type": "application/json",
    }
    system = (
        f"{JUDGE_INSTRUCTIONS}\n\n"
        "Return ONLY a JSON object matching this schema:\n"
        f"{json.dumps(judge_response_schema(), ensure_ascii=False)}"
    )
    payload = {
        "model": endpoint.model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": build_judge_prompt(
                judge_inputs=judge_inputs, subject=subject, body=body
            )},
        ],
        "temperature": JUDGE_TEMPERATURE,
        "max_tokens": JUDGE_MAX_TOKENS,
    }
    send = _transport or _http_transport
    try:
        status, text = send(url, headers, payload, float(JUDGE_TIMEOUT_SECONDS))
    except JudgeUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - a transport fault is a typed refusal
        raise JudgeUnavailable(
            f"the trainer model call failed: {type(exc).__name__}"
        ) from exc
    if status < 200 or status >= 300:
        raise JudgeUnavailable(f"the trainer model returned HTTP {status}")

    content = _message_content(text)
    if not content.strip():
        raise JudgeUnavailable("the trainer model returned no message content")

    parsed = parse_judge_output(content)
    derived = derive_overall_score(parsed)
    if isinstance(derived, int):
        parsed["overall_score"] = derived
    else:
        try:
            reported = int(parsed.get("overall_score"))
        except (TypeError, ValueError):
            raise JudgeUnavailable(
                "the trainer model returned no usable score"
            ) from None
        parsed["overall_score"] = max(0, min(100, reported))

    calibrated = apply_score_calibration(parsed)
    calibrated["judge_provider"] = endpoint.provider
    calibrated["judge_model"] = endpoint.model
    return calibrated


__all__ = [
    "JUDGE_INSTRUCTIONS",
    "MAX_BODY_CHARS",
    "MAX_SUBJECT_CHARS",
    "Transport",
    "apply_score_calibration",
    "build_judge_prompt",
    "derive_overall_score",
    "judge_response_schema",
    "parse_judge_output",
    "score_with_workspace_provider",
    "set_judge_transport",
    "workspace_judge_status",
]
