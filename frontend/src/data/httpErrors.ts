/**
 * Operator-facing error copy — the subset of `frontend/src/data/httpErrors.ts`
 * that Binah renders.
 *
 * Kept verbatim and in its original order; the exported helpers Binah calls are
 * `readApiErrorMessage`, `readThrownErrorMessage` and `isAuthError`, and this file
 * contains their full dependency set and nothing else. The agent-error recovery
 * copy the original module also carried (in-app assistant setup/retry paths) does
 * not exist in this product, so it is not copied.
 */
import { ApiClientError } from '@/data/apiClient';

type ErrorPayload = {
  error?: unknown;
  detail?: unknown;
  code?: unknown;
  message?: unknown;
  messages?: unknown;
};

export const SESSION_EXPIRED_USER_MESSAGE = 'Your session expired. Log in again to continue.';

/**
 * The tenant-pin failure class (X-01): the server flushed the session and 401'd
 * because the request's address could not be pinned to the session's
 * organization (`SECURITY tenant_pin_failure`, backend/tenancy/middleware.py).
 *
 * This is NOT an expiry and NOT "you are not signed in". Surfaces that rewrite
 * every 401 into session-expired copy told the operator a lie here: the session
 * had just been minted. The server body carries this code plus the same fixed
 * `reason=` token its security log emits, so the client can tell the classes
 * apart and render what actually happened.
 */

export const CSRF_SEND_FAILED_USER_MESSAGE =
  "Your changes didn't send — nothing was saved. Try again.";

/**
 * Copy for a 403 that carries no usable server sentence.
 *
 * Deliberately does not name a cause. A bodyless 403 can be a CSRF failure, a
 * tenant mismatch, a role denial or an entitlement denial, so the role-shaped
 * idiom used elsewhere in the shell would assert something unverified. Reads
 * correctly for a denied read and for a denied action.
 */

export const PERMISSION_DENIED_USER_MESSAGE = 'You do not have permission for this.';

/**
 * Copy for an AG-UI RUN_ERROR the server settled as a provider timeout
 * (`code: 'provider_timeout'`): the provider produced no stream activity within
 * its bounded wait (backend ai_agents/provider_stream_watchdog.py). The
 * sentence names the remedy — the org's AI provider configuration — because
 * that is the one thing a retry cannot fix on its own.
 */

export const ARIA_INVALID_REQUEST_USER_MESSAGE =
  "Binah couldn't continue this conversation. Try again, or start a new conversation.";

/** Nested `error.code` values whose server sentence is replaced by fixed copy. */

const NESTED_ERROR_CODE_COPY: Readonly<Record<string, string>> = {
  invalid_agui_request: ARIA_INVALID_REQUEST_USER_MESSAGE,
};

function nestedErrorCodeCopy(value: unknown): string | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const code = (value as { code?: unknown }).code;
  if (typeof code !== 'string') return null;
  return Object.prototype.hasOwnProperty.call(NESTED_ERROR_CODE_COPY, code)
    ? NESTED_ERROR_CODE_COPY[code]
    : null;
}

/** Longest sentence shown to an operator before it is elided. */

const MAX_OPERATOR_SENTENCE = 300;

/**
 * Recovery a failure actually admits. Mirrors the backend's declared
 * vocabulary (`ai_agents/error_sanitization.py`) so the affordance is derived
 * from a fact the server states, never guessed at the surface.
 */

function nestedAuthMessage(payload: ErrorPayload): string | null {
  const messages = payload.messages;
  if (!Array.isArray(messages) || messages.length === 0) {
    return null;
  }
  const first = messages[0];
  if (first && typeof first === 'object' && 'message' in first) {
    const message = (first as { message?: unknown }).message;
    return typeof message === 'string' ? message : null;
  }
  return null;
}

function looksLikeTokenError(text: string, code?: string): boolean {
  const normalized = text.toLowerCase();
  return (
    code === 'token_not_valid' ||
    normalized.includes('token is invalid') ||
    normalized.includes('token not valid') ||
    normalized.includes('errordetail')
  );
}

/**
 * Recognise a CSRF rejection, which arrives as a 403 rather than a 401.
 *
 * DRF's stock `SessionAuthentication` enforces CSRF and raises
 * `PermissionDenied('CSRF Failed: ...')` (see the authentication classes in
 * backend/binah/settings.py). Callers omit `X-CSRFToken` when the cookie is
 * absent, so a missing or stale cookie produces this on every mutation.
 *
 * CSRF is its own class: it is never the session-expired story. The two
 * flavours differ in remedy only (see csrfFailureClass).
 */

function looksLikeCsrfFailure(text: string): boolean {
  return text.toLowerCase().includes('csrf');
}

/**
 * The origin-mismatch flavour: `CSRF Failed: Origin checking failed - ...`
 * (or Django's "does not match any trusted origins"). Signing in again cannot
 * fix a trusted-origins gap, so this one is not an auth failure at all.
 */

function looksLikeCsrfOriginFailure(text: string): boolean {
  const normalized = text.toLowerCase();
  return (
    normalized.includes('origin checking') ||
    normalized.includes('does not match any trusted origins')
  );
}

/**
 * Classify a CSRF rejection from a raw payload/message: 'origin' (config gap,
 * not an auth failure), 'token' (missing/stale csrftoken — re-login re-issues
 * the cookie and is the remedy), or null when this is not CSRF.
 */

export function csrfFailureClass(payload: unknown): 'origin' | 'token' | null {
  const text =
    typeof payload === 'string'
      ? payload
      : payload && typeof payload === 'object'
        ? JSON.stringify(payload)
        : '';
  if (!looksLikeCsrfFailure(text)) return null;
  return looksLikeCsrfOriginFailure(text) ? 'origin' : 'token';
}

/**
 * True for a body that is itself an HTML document.
 *
 * Django serves its stock HTML page whenever a route has no view — a missing
 * `@action` answers `<!doctype html>…` at 404, not JSON — and requestJson
 * delivers a non-JSON body as raw text, so without this guard the markup
 * becomes the operator-visible sentence in an error banner. Operators must
 * never read markup: an HTML body is treated as "no usable message", so the
 * caller falls through to the status-based copy instead (404 -> 'Request
 * failed', 401 -> the expired-session message, 403 -> the permission copy).
 */

function looksLikeHtmlDocument(text: string): boolean {
  const normalized = text.trimStart().toLowerCase();
  return normalized.startsWith('<!doctype html') || normalized.startsWith('<html');
}

/**
 * True for a snake_case machine code such as `readiness_selection_blocked` or
 * `engine_paused_write`. Backends put these in fields the message branches
 * read, and a code must never reach an operator as the primary sentence.
 * Callers treat a code as "no usable message" and fall through.
 */

function isMachineCode(value: string): boolean {
  return /^[a-z0-9]+(?:_[a-z0-9]+)+$/.test(value);
}

/**
 * Collapse a candidate to one line and bound its length.
 *
 * Some error bodies interpolate a raw framework diagnostic (for example
 * `str(exc)` on a validation error), which can be multi-line. The panel that
 * renders this expects a sentence.
 */

function sanitizeOperatorSentence(value: string): string {
  const collapsed = value.replace(/\s+/g, ' ').trim();
  return collapsed.length > MAX_OPERATOR_SENTENCE
    ? `${collapsed.slice(0, MAX_OPERATOR_SENTENCE - 1)}…`
    : collapsed;
}

/**
 * Resolve one candidate string into the sentence an operator should read.
 *
 * Returns null when the candidate cannot be shown — empty, an HTML document, or
 * a machine code — so the caller falls through to the next branch. Every
 * candidate runs the same token and CSRF checks, so no branch can leak a raw
 * auth diagnostic.
 */

function operatorSentence(candidate: string, code?: string): string | null {
  const text = sanitizeOperatorSentence(candidate);
  if (!text) {
    return null;
  }
  if (looksLikeCsrfFailure(text)) {
    return CSRF_SEND_FAILED_USER_MESSAGE;
  }
  if (looksLikeTokenError(text, code)) {
    return SESSION_EXPIRED_USER_MESSAGE;
  }
  if (looksLikeHtmlDocument(text)) {
    return null;
  }
  return isMachineCode(text) ? null : text;
}

/** Read `error.message` from the nested `{error: {code, message}}` envelope. */

function nestedErrorObjectMessage(value: unknown): string | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return null;
  }
  const message = (value as { message?: unknown }).message;
  return typeof message === 'string' && message.trim() ? message : null;
}

function isBrowserFetchTransportFailure(err: Error): boolean {
  return err instanceof TypeError && err.message.trim().toLowerCase() === 'failed to fetch';
}

/**
 * Flatten a DRF field-keyed validation body into one sentence.
 *
 * Two value shapes reach the browser and both are handled. A ValidationError
 * raised inside serializer validation passes through `as_serializer_error`,
 * which forces every value to a list, so the body is `{field: ["..."]}`. One
 * raised in a view or a model bypasses that coercion entirely and keeps its
 * bare string, so the body is `{field: "..."}`. Handling only lists would miss
 * the second, and this repo raises it from views in the sequence paths this
 * app calls.
 *
 * Every field is joined rather than only the first, so a rejection naming two
 * fields does not silently drop one. Returns null when nothing usable is
 * present, leaving the caller's fallback in place.
 */

function readFieldKeyedMessages(payload: unknown): string | null {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    return null;
  }
  const record = payload as Record<string, unknown>;
  // Coordinated producer metadata is not a DRF field validation body.
  if (
    typeof record.code === 'string' &&
    isMachineCode(record.code) &&
    typeof record.retryable === 'boolean' &&
    (record.recovery === 'retry' || record.recovery === 'setup' || record.recovery === 'contact_admin')
  ) {
    return null;
  }
  const collected: string[] = [];
  for (const value of Object.values(payload as Record<string, unknown>)) {
    if (typeof value === 'string' && value.trim()) {
      collected.push(value.trim());
      continue;
    }
    if (Array.isArray(value)) {
      for (const entry of value) {
        if (typeof entry === 'string' && entry.trim()) {
          collected.push(entry.trim());
        }
      }
    }
  }
  return collected.length > 0 ? collected.join(' ') : null;
}

export function readApiErrorMessage(payload: unknown, status?: number): string {
  const record: ErrorPayload | null =
    payload && typeof payload === 'object' ? (payload as ErrorPayload) : null;
  const code = typeof record?.code === 'string' ? record.code : undefined;

  if (typeof payload === 'string') {
    const message = operatorSentence(payload);
    if (message) {
      return message;
    }
  } else if (record) {
    // `error` keeps precedence over `detail`. Two shapes occur: a bare string,
    // and the nested {error: {code, message}} envelope the AG-UI feature gate
    // emits. Only the nested `message` is operator copy — `error.code` is a
    // machine code and is never surfaced.
    if (typeof record.error === 'string') {
      const message = operatorSentence(record.error, code);
      if (message) {
        return message;
      }
    } else {
      const fixedCopy = nestedErrorCodeCopy(record.error);
      if (fixedCopy) {
        return fixedCopy;
      }
      const nestedError = nestedErrorObjectMessage(record.error);
      if (nestedError) {
        const message = operatorSentence(nestedError, code);
        if (message) {
          return message;
        }
      }
    }

    if (typeof record.detail === 'string') {
      const message = operatorSentence(record.detail, code);
      if (message) {
        return message;
      }
    }

    const nested = nestedAuthMessage(record);
    if (nested) {
      const message = operatorSentence(nested, code);
      if (message) {
        return message;
      }
    }
  }

  // 401 alone means the credential is gone or expired, and signing in again is
  // the remedy. 403 deliberately does NOT map here: it means authenticated but
  // not permitted, where re-login cannot change the outcome. Mapping the two
  // together reported every authorization denial as an expired session and sent
  // operators to a login page in a loop. CSRF 403s keep their own copy, mapped
  // per-candidate above.
  if (status === 401) {
    return SESSION_EXPIRED_USER_MESSAGE;
  }

  // A refusal envelope states its operator sentence in a top-level `message`
  // beside machine tokens that must never reach the operator. The v4
  // collaborative-brief refusal (BriefRefusalV1) is
  // {schema_version: 'brief-refusal.v1', code: 'invalid_transition',
  //  message: 'Collaborative authoring is disabled'}
  // (backend/sequences/motion_brief_contracts.py:365-369, returned by
  // capability_save at backend/sequences/views/builder.py:376-382). It has no
  // `error` and no `detail`, so none of the branches above match and the
  // field-keyed flatten below joined every string value — schema_version, code
  // and message — into 'brief-refusal.v1 invalid_transition <sentence>', which
  // isMachineCode cannot reject because it contains spaces. `message` is the
  // one operator-copy field in that body, exactly as in the nested
  // {error: {code, message}} envelope and the approvals policy-block body
  // (backend/approvals/views.py:_policy_refusal_body), so it is read here as
  // the sentence and never as a token.
  if (typeof record?.message === 'string') {
    const message = operatorSentence(record.message, code);
    if (message) {
      return message;
    }
  }

  // DRF field validation rejects with a field-keyed body, e.g.
  // {"status": ["Sequence must have at least one step before activation."]}
  // from SequenceWriteSerializer.validate, or
  // {"sequence": "Only draft sequence steps can be edited."} raised straight
  // from a view. None of the branches above match either shape, so both used to
  // fall through to 'Request failed' and the operator could tell the write had
  // failed but not why.
  //
  // Placed AFTER the 401 mapping deliberately: an expired session that happens
  // to carry a field-keyed body must still read as an expired session.
  const fieldMessages = readFieldKeyedMessages(payload);
  if (fieldMessages) {
    // Run the same checks every other branch runs. Without them a token failure
    // arriving at 400 would leak a raw code to the operator, and a body whose
    // only string is a machine code would surface that code as the sentence.
    const code =
      payload && typeof payload === 'object' ? (payload as ErrorPayload).code : undefined;
    const message = operatorSentence(fieldMessages, typeof code === 'string' ? code : undefined);
    if (message) {
      return message;
    }
  }

  // Nothing usable came back, but the status still says why. Without this a
  // permission denial with an empty, absent or code-only body would read as the
  // bare 'Request failed', which tells the operator nothing actionable.
  if (status === 403) {
    return PERMISSION_DENIED_USER_MESSAGE;
  }

  return 'Request failed';
}

/**
 * True only when signing in again can fix the failure.
 *
 * 403 is excluded on purpose. It means authenticated but not permitted, so
 * clearing and re-establishing the session changes nothing; callers that treat
 * this as an expired session replace the server's own explanation with copy
 * that sends the operator to a login page in a loop. A CSRF 403 is split: the
 * missing/stale-csrftoken flavour still returns true because re-login re-issues
 * the cookie and is genuinely the remedy, while the origin-mismatch flavour
 * returns false because only trusted-origins configuration fixes it.
 */

export function isAuthError(payload: unknown, status?: number): boolean {
  if (status === 401) {
    return true;
  }
  const csrf = csrfFailureClass(payload);
  if (csrf) {
    // A stale/missing csrftoken is genuinely fixed by signing in again (the
    // cookie is re-issued); an origin rejection is not — the origin must be
    // trusted by configuration. Neither is an expired session.
    return csrf === 'token';
  }
  const message = readApiErrorMessage(payload, status);
  return message.includes('session expired') || message.includes('Log in again');
}

export function readThrownErrorMessage(err: unknown, fallback: string): string {
  if (err instanceof ApiClientError) {
    return readApiErrorMessage(err.payload, err.status);
  }
  if (err instanceof Error) {
    if (isBrowserFetchTransportFailure(err)) {
      return fallback;
    }
    if (looksLikeCsrfFailure(err.message)) {
      return CSRF_SEND_FAILED_USER_MESSAGE;
    }
    if (looksLikeTokenError(err.message)) {
      return SESSION_EXPIRED_USER_MESSAGE;
    }
    return err.message || fallback;
  }
  return fallback;
}

/** Narrow an untyped `Error.cause` to the envelope without trusting its shape. */
