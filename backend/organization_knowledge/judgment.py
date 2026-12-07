"""Typed client for the baked-in Jev decision service (OpenRouter Decisions API).

Jev is platform infrastructure: one shared platform-level key, never part of the
per-organization governed AI provider settings. The client owns the System One
request/response contract (`{state, model, questions}` -> typed answers with
probabilities), a bounded in-process content-hash cache, a per-organization token
bucket, and a circuit breaker. Every failure degrades to "unavailable": callers
route deterministically and the knowledge loop never blocks on this service.

Judgments are annotations and ordering only. Nothing here accepts, publishes,
activates, or dismisses knowledge; admission authority stays with the registered
authorities and human review (D26).
"""

from __future__ import annotations

import hashlib
import http.cookiejar
import json
import math
import os
import threading
import time
from collections import OrderedDict
from typing import Any, Literal, Mapping, NamedTuple

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from django.conf import settings

from task_outbox import paid_call_scope

DECISIONS_ENDPOINT_DEFAULT = "https://openrouter.ai/api/alpha/decisions"
JEV_MODEL_PIN = "typesafe/jev-1.14"
#: Platform default for one request's timeout when the caller gives no deadline.
#: FAULT-3 (B1): the live value is the setting ``JEV_REQUEST_TIMEOUT_SECONDS``
#: (bounded 0.5..120 s); this constant is only its default.
REQUEST_TIMEOUT_SECONDS = 12.0
MAX_STATE_CHARACTERS = 24_000
MAX_QUESTIONS_PER_REQUEST = 16
CACHE_MAX_ENTRIES = 512
BUCKET_CAPACITY = 30
BUCKET_REFILL_PER_SECOND = 0.5
BREAKER_FAILURE_THRESHOLD = 3
BREAKER_COOLDOWN_SECONDS = 120.0

RetryableStatus = frozenset({429, 500, 502, 503, 504, 529})

#: FAULT-2 (B3): the longest ``Retry-After`` a 429 may ask for and still be waited
#: out ONCE inside the call. A longer ask (or none) skips with ``rate_limited`` at
#: once, as before. Setting ``JEV_RETRY_AFTER_MAX_SECONDS``; the wait never runs
#: past the caller's deadline.
DEFAULT_RETRY_AFTER_MAX_SECONDS = 10.0


def retry_after_seconds(headers: Any) -> float | None:
    """``Retry-After`` as seconds (integer or decimal), or ``None``. HTTP dates are ignored."""

    try:
        raw = headers.get("Retry-After") if headers is not None else None
    except Exception:  # noqa: BLE001 - an odd header object is "no hint"
        return None
    try:
        value = float(str(raw).strip()) if raw is not None else None
    except ValueError:
        return None
    if value is None or not math.isfinite(value) or value < 0:
        return None
    return value


def request_timeout_seconds() -> float:
    """The request timeout used when the caller gives no deadline (setting, bounded)."""

    try:
        value = float(getattr(settings, "JEV_REQUEST_TIMEOUT_SECONDS", REQUEST_TIMEOUT_SECONDS))
    except (TypeError, ValueError):
        return REQUEST_TIMEOUT_SECONDS
    if not math.isfinite(value):
        return REQUEST_TIMEOUT_SECONDS
    return min(120.0, max(0.5, value))


def _retry_after_max_seconds() -> float:
    try:
        return max(0.0, float(getattr(settings, "JEV_RETRY_AFTER_MAX_SECONDS", DEFAULT_RETRY_AFTER_MAX_SECONDS)))
    except (TypeError, ValueError):
        return DEFAULT_RETRY_AFTER_MAX_SECONDS

DECISION_OK = "ok"

# Availability skip reasons, in the order they are checked. ``over_budget``
# means the state exceeds MAX_STATE_CHARACTERS: a read-path caller skips, while
# ``decide()`` keeps raising for annotation callers that must filter first.
SKIP_UNCONFIGURED = "unconfigured"
SKIP_OVER_BUDGET = "over_budget"
SKIP_TIMEOUT = "timeout"
SKIP_BREAKER_OPEN = "breaker_open"
SKIP_THROTTLED = "throttled"
SKIP_HTTP_ERROR = "http_error"
SKIP_BAD_RESPONSE = "bad_response"
# The three provider answers an operator must act on differently, so they are not
# folded into ``http_error``: a stale or wrong key (401/403) and no credits (402)
# do not recover by waiting, and a rate limit (429) does. ``http_error`` keeps
# 5xx, 529 and every other refusal.
SKIP_CREDENTIAL_REJECTED = "credential_rejected"
SKIP_NO_CREDITS = "no_credits"
SKIP_RATE_LIMITED = "rate_limited"
#: FAULT-3: the stage's run is already terminal (cancelled, target met), so no
#: paid call was made. Never an answer.
SKIP_RUN_CANCELLED = "run_cancelled"
#: The durable memo's call name (``task_outbox.paid_call_scope``).
MEMO_CALL = "jev.decide"


def http_skip_reason(status_code: int) -> str:
    """The specific skip reason for one refused HTTP status."""

    if status_code in (401, 403):
        return SKIP_CREDENTIAL_REJECTED
    if status_code == 402:
        return SKIP_NO_CREDITS
    if status_code == 429:
        return SKIP_RATE_LIMITED
    return SKIP_HTTP_ERROR


class JudgmentError(RuntimeError):
    """Raised when the decision service contract is violated."""


class JudgmentUnavailableError(JudgmentError):
    """The service is unconfigured, rate-limited, breaker-open, or failing."""


class _ContractModel(BaseModel):
    """The outbound question contract: a field we did not declare is a bug."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class _ResponseModel(BaseModel):
    """An inbound provider answer: strict on what we read, tolerant of additions.

    The decisions API adds metadata to a response without a version bump —
    ``usage.cost``, ``id`` and ``provider`` are on every live 200 today, and
    none of them is part of the question contract. Parsing that answer with
    ``extra="forbid"`` raises ``ValidationError``, which the client correctly
    reports as ``bad_response`` and every caller then routes deterministically.
    A valid judgment is therefore discarded as if the service had failed, so
    the response models ignore additive fields while the question models above
    keep refusing them.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)


class NoulQuestion(_ContractModel):
    type: Literal["noul"] = "noul"
    instructions: str = Field(min_length=1)
    criteria: Mapping[str, str] | None = None


class ChoiceQuestion(_ContractModel):
    type: Literal["choice"] = "choice"
    instructions: str = Field(min_length=1)
    criteria: Mapping[str, str | None] = Field(min_length=2)


class ScoreQuestion(_ContractModel):
    type: Literal["score"] = "score"
    instructions: str = Field(min_length=1)
    criteria: list[str] = Field(min_length=2)


JudgmentQuestion = NoulQuestion | ChoiceQuestion | ScoreQuestion


class NoulAnswer(_ResponseModel):
    type: Literal["noul"]
    noul: float


class ChoiceAnswer(_ResponseModel):
    type: Literal["choice"]
    choice: str
    probabilities: Mapping[str, float]
    confidence: float


class ScoreAnswer(_ResponseModel):
    type: Literal["score"]
    score: float
    legend: Mapping[str, str]
    probabilities: Mapping[str, float]
    confidence: float


JudgmentAnswer = NoulAnswer | ChoiceAnswer | ScoreAnswer


class JudgmentUsage(_ResponseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    # The provider returns the charge for the call. Captured rather than
    # ignored so a receipt can report a measured cost instead of re-deriving
    # one from tokens.
    cost: float | None = None


class JudgmentResponse(_ResponseModel):
    model: str
    answers: Mapping[str, JudgmentAnswer]
    usage: JudgmentUsage = Field(default_factory=JudgmentUsage)
    # Additive provider metadata: present on every live answer, absent in mocks.
    id: str | None = None
    provider: str | None = None
    # Wall-clock milliseconds of the HTTP call that produced this answer, stamped
    # by the client (never read from the provider body). A cache hit carries 0.0:
    # it waited for nothing. Callers read it with ``getattr(response, "latency_ms",
    # 0.0)`` to persist Jev waiting on the judgment record.
    latency_ms: float = 0.0

    @property
    def input_tokens(self) -> int:
        return self.usage.input_tokens

    @property
    def cost_usd(self) -> float:
        return float(self.usage.cost or 0.0)

    @property
    def output_tokens(self) -> int:
        return self.usage.output_tokens


class JudgmentDecision(NamedTuple):
    """The read-path contract of ``decide_with_status``.

    ``status`` is ``DECISION_OK`` with a response, or exactly one skip
    reason with ``response=None``. Callers fail closed: a skip is a routing
    instruction, never an answer and never an exception.
    """

    response: JudgmentResponse | None
    status: str

    @property
    def ok(self) -> bool:
        return self.status == DECISION_OK and self.response is not None

    @property
    def skip_reason(self) -> str | None:
        return None if self.ok else self.status


def _api_key() -> str:
    return str(
        getattr(settings, "JEV_DECISIONS_API_KEY", "")
        or __import__("os").environ.get("JEV_DECISIONS_API_KEY", "")
        or ""
    ).strip()


def _endpoint() -> str:
    return str(getattr(settings, "JEV_DECISIONS_ENDPOINT", "") or "").strip() or (
        DECISIONS_ENDPOINT_DEFAULT
    )


def is_configured() -> bool:
    """False means every caller must route deterministically."""
    return bool(_api_key())


def judgment_cache_key(state: Any, questions: Mapping[str, Any], model: str = JEV_MODEL_PIN) -> str:
    payload = json.dumps(
        {"model": model, "state": state, "questions": _plain(questions)},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def memo_fingerprint(state: Any, questions: Mapping[str, Any], model: str = JEV_MODEL_PIN) -> dict[str, str]:
    """The durable memo fingerprint: question-set hash, state hash and resolved model id."""

    def digest(value: Any) -> str:
        return hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        ).hexdigest()

    return {"questions": digest(_plain(questions)), "state": digest(state), "model": str(model)}


def _plain(questions: Mapping[str, Any]) -> dict[str, Any]:
    """The wire shape of the questions: no nulls for fields the caller omitted.

    ``exclude_none`` is load-bearing, not tidiness. ``NoulQuestion.criteria`` is
    ``Mapping[str, str] | None = None``, and a bare ``model_dump()`` emits
    ``"criteria": null`` for every question that does not use criteria — which
    is every question the rerank job asks. The decisions endpoint validates the
    field as an object when present and answers 400 with
    ``invalid_type`` at ``questions.<key>.criteria`` (\"expected object,
    received null\"), measured on staging 2026-10-26 against a mounted, valid,
    funded key:

        app path:   400, skipped http_error, 0 tokens
        raw probe:  200, noul 0.87, 282 in / 20 out

    The client collapses a 400 to the ``http_error`` skip by design, so the
    judgment silently never ran and looked exactly like an invalid key. A
    required field (``ChoiceQuestion.criteria``) is unaffected: pydantic only
    drops keys whose value is None.
    """
    plain: dict[str, Any] = {}
    for key, value in questions.items():
        plain[str(key)] = (
            value.model_dump(exclude_none=True) if isinstance(value, BaseModel) else value
        )
    return plain


class _TokenBucket:
    def __init__(self, capacity: int, refill_per_second: float) -> None:
        self.capacity = float(capacity)
        self.tokens = float(capacity)
        self.refill_per_second = refill_per_second
        self.updated = time.monotonic()
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            now = time.monotonic()
            self.tokens = min(
                self.capacity, self.tokens + (now - self.updated) * self.refill_per_second
            )
            self.updated = now
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


class _Cache:
    def __init__(self, max_entries: int) -> None:
        self.max_entries = max_entries
        self._entries: OrderedDict[str, JudgmentResponse] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> JudgmentResponse | None:
        with self._lock:
            response = self._entries.get(key)
            if response is not None:
                self._entries.move_to_end(key)
            return response

    def put(self, key: str, response: JudgmentResponse) -> None:
        with self._lock:
            self._entries[key] = response
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)


class _Breaker:
    def __init__(self, threshold: int, cooldown_seconds: float) -> None:
        self.threshold = threshold
        self.cooldown_seconds = cooldown_seconds
        self.consecutive_failures = 0
        self.opened_at: float | None = None
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            if self.opened_at is None:
                return True
            if time.monotonic() - self.opened_at >= self.cooldown_seconds:
                self.opened_at = None
                self.consecutive_failures = 0
                return True
            return False

    def record_success(self) -> None:
        with self._lock:
            self.consecutive_failures = 0
            self.opened_at = None

    def record_failure(self) -> None:
        with self._lock:
            self.consecutive_failures += 1
            if self.consecutive_failures >= self.threshold:
                self.opened_at = time.monotonic()


class JudgmentClient:
    """One shared platform client. Org scope keys the token bucket only.

    The bucket is per organization so one noisy tenant cannot spend every
    other tenant's request budget. The content-hash cache and the circuit
    breaker are shared service-health state: a cached judgment is the same
    judgment for any caller, and an upstream outage is not tenant-specific.
    """

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        bucket: _TokenBucket | None = None,
        cache: _Cache | None = None,
        breaker: _Breaker | None = None,
        sleeper: Any = None,
    ) -> None:
        self._transport = transport
        self._sleeper = sleeper if sleeper is not None else time.sleep
        self._fixed_bucket = bucket
        self._buckets: dict[str, _TokenBucket] = {}
        self._buckets_lock = threading.Lock()
        self._cache = cache or _Cache(CACHE_MAX_ENTRIES)
        self._breaker = breaker or _Breaker(BREAKER_FAILURE_THRESHOLD, BREAKER_COOLDOWN_SECONDS)
        self._http_client: httpx.Client | None = None
        self._http_client_pid: int | None = None
        self._http_client_lock = threading.Lock()

    def _get_http_client(self) -> httpx.Client:
        """Lazily initialize one shared keep-alive httpx.Client for TLS/TCP reuse.

        Cookie persistence is disabled so upstream ``Set-Cookie`` headers can never
        leak across organizations or accumulate unboundedly. PID tracking drops
        any inherited parent reference across ``os.fork()`` without closing the
        parent process's live sockets.
        """

        current_pid = os.getpid()
        client = self._http_client
        if client is not None and not client.is_closed and self._http_client_pid == current_pid:
            return client
        with self._http_client_lock:
            client = self._http_client
            if client is None or client.is_closed or self._http_client_pid != current_pid:
                if self._transport is not None:
                    client = httpx.Client(transport=self._transport)
                else:
                    client = httpx.Client(
                        limits=httpx.Limits(
                            max_connections=32,
                            max_keepalive_connections=16,
                            keepalive_expiry=30.0,
                        )
                    )
                client.cookies.jar.set_policy(
                    http.cookiejar.DefaultCookiePolicy(allowed_domains=[])
                )
                self._http_client = client
                self._http_client_pid = current_pid
            return client

    def close(self) -> None:
        with self._http_client_lock:
            client = self._http_client
            pid = self._http_client_pid
            self._http_client = None
            self._http_client_pid = None
        if client is not None and pid == os.getpid() and not client.is_closed:
            client.close()

    def _bucket_for(self, organization_id: str) -> _TokenBucket:
        if self._fixed_bucket is not None:
            return self._fixed_bucket
        key = str(organization_id)
        with self._buckets_lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = _TokenBucket(BUCKET_CAPACITY, BUCKET_REFILL_PER_SECOND)
                self._buckets[key] = bucket
            return bucket

    def availability(self, organization_id: str) -> str:
        if not is_configured():
            return "unconfigured"
        if not self._breaker.allow():
            return "breaker_open"
        if not self._bucket_for(organization_id).take():
            return "throttled"
        return "available"

    def decide(
        self,
        *,
        organization_id: str,
        state: Any,
        questions: Mapping[str, JudgmentQuestion],
    ) -> JudgmentResponse | None:
        """Return typed answers, or None when the service cannot serve this org now.

        None is the contract: callers treat it as "no judgment available" and
        route deterministically. It is never an answer to a question.
        """
        decision = self.decide_with_status(
            organization_id=organization_id,
            state=state,
            questions=questions,
        )
        if decision.ok:
            return decision.response
        if decision.status == SKIP_OVER_BUDGET:
            # Annotation callers keep today's contract: oversize state is a
            # caller bug, so it stays a raised error on this path.
            raise JudgmentError(
                f"state exceeds the {MAX_STATE_CHARACTERS}-character judgment "
                "bound; filter in code first"
            )
        return None

    def decide_with_status(
        self,
        *,
        organization_id: str,
        state: Any,
        questions: Mapping[str, JudgmentQuestion],
        deadline: float | None = None,
    ) -> JudgmentDecision:
        """Like ``decide``, but returns the skip reason instead of only None.

        ``deadline`` is a ``time.monotonic()`` value. When the remaining budget
        is spent before the request starts, the call skips with ``timeout``;
        when a request is started, its httpx timeout is the budget remaining
        at that moment. An httpx timeout covers each connect/read/write/pool
        step, not the total, so the caller still needs one wall-clock wait
        (see ``judgment_rerank``) to bound the whole step.

        An oversized state skips with ``over_budget`` here instead of raising:
        read-path callers must fail closed, not except.
        """
        if not questions:
            raise JudgmentError("decide requires at least one question")
        if len(questions) > MAX_QUESTIONS_PER_REQUEST:
            raise JudgmentError("too many questions in one request")
        if not is_configured():
            return JudgmentDecision(None, SKIP_UNCONFIGURED)

        rendered = json.dumps(state, default=str, ensure_ascii=False)
        if len(rendered) > MAX_STATE_CHARACTERS:
            return JudgmentDecision(None, SKIP_OVER_BUDGET)
        bounded_state = state

        cache_key = judgment_cache_key(bounded_state, questions)
        cached = self._cache.get(cache_key)
        if cached is not None:
            return JudgmentDecision(cached, DECISION_OK)

        # FAULT-3: an answer this child's stage already paid for (a second
        # delivery, a kill-and-rerun) is reused from the durable memo.
        fingerprint = memo_fingerprint(bounded_state, questions)
        remembered = paid_call_scope.recall(MEMO_CALL, fingerprint)
        if remembered is not None:
            try:
                replayed = JudgmentResponse.model_validate(remembered)
            except (ValueError, ValidationError):
                replayed = None
            if replayed is not None:
                self._cache.put(cache_key, replayed)
                return JudgmentDecision(replayed, DECISION_OK)
        # FAULT-3: a cancelled run makes no further paid call.
        if paid_call_scope.cancelled():
            return JudgmentDecision(None, SKIP_RUN_CANCELLED)

        if deadline is not None and time.monotonic() >= deadline:
            return JudgmentDecision(None, SKIP_TIMEOUT)
        if not self._breaker.allow():
            return JudgmentDecision(None, SKIP_BREAKER_OPEN)
        if not self._bucket_for(organization_id).take():
            return JudgmentDecision(None, SKIP_THROTTLED)

        default_timeout = request_timeout_seconds()
        timeout = default_timeout
        if deadline is not None:
            timeout = max(0.05, deadline - time.monotonic())

        body = {
            "model": JEV_MODEL_PIN,
            "state": bounded_state,
            "questions": _plain(questions),
        }
        started = time.monotonic()
        # The window a ``Retry-After`` wait must fit in: the caller's deadline, or
        # this call's own request timeout when the caller gave none.
        window_end = deadline if deadline is not None else started + default_timeout
        waited = False
        reopened = False
        while True:
            client: httpx.Client | None = None
            try:
                client = self._get_http_client()
                response = client.post(
                    _endpoint(),
                    headers={
                        "Authorization": f"Bearer {_api_key()}",
                        "Content-Type": "application/json",
                    },
                    json=body,
                    timeout=httpx.Timeout(timeout),
                )
            except httpx.TimeoutException:
                self._breaker.record_failure()
                return JudgmentDecision(None, SKIP_TIMEOUT)
            except RuntimeError:
                if client is not None and client.is_closed and not reopened:
                    reopened = True
                    if deadline is not None:
                        if time.monotonic() >= deadline:
                            self._breaker.record_failure()
                            return JudgmentDecision(None, SKIP_TIMEOUT)
                        timeout = max(0.05, deadline - time.monotonic())
                    continue
                self._breaker.record_failure()
                return JudgmentDecision(None, SKIP_HTTP_ERROR)
            except (httpx.HTTPError, OSError):
                self._breaker.record_failure()
                return JudgmentDecision(None, SKIP_HTTP_ERROR)
            if response.status_code != 429 or waited:
                break
            # FAULT-2 (B3): honour ``Retry-After`` once, bounded by the setting and
            # the window. Without the header, or with a longer ask, skip at once.
            wait = retry_after_seconds(response.headers)
            if (
                wait is None
                or wait > _retry_after_max_seconds()
                or time.monotonic() + wait >= window_end
            ):
                break
            self._sleeper(wait)
            waited = True
            if deadline is not None:
                timeout = max(0.05, deadline - time.monotonic())

        if response.status_code in RetryableStatus or response.status_code >= 400:
            self._breaker.record_failure()
            return JudgmentDecision(None, http_skip_reason(response.status_code))

        elapsed_ms = max(0.0, (time.monotonic() - started) * 1000.0)
        try:
            parsed = JudgmentResponse.model_validate(response.json())
        except (ValueError, ValidationError):
            self._breaker.record_failure()
            return JudgmentDecision(None, SKIP_BAD_RESPONSE)

        self._breaker.record_success()
        self._cache.put(cache_key, parsed)
        # Only an answered call is remembered; every skip above returned first.
        paid_call_scope.remember(MEMO_CALL, fingerprint, parsed.model_dump(mode="json"))
        # The cache keeps the answer with no wait on it; only this caller waited.
        return JudgmentDecision(parsed.model_copy(update={"latency_ms": elapsed_ms}), DECISION_OK)


CLIENT = JudgmentClient()
